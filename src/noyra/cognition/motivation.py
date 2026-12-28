from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.events import EventStore
from noyra.core.payload_codec import decompress_text
from noyra.core.relationship_identity import context_rows
from noyra.core.source_provenance import (
    SourceProvenance,
    classify_source_event_ids_json,
    classify_source_event_row,
)
from noyra.core.types import canonical_json, content_hash, new_id, utc_now
from noyra.mind.errors import CausalValidationError
from noyra.mind.validation import validate_event_ids
from noyra.model import ModelGateway, ModelMessage
from noyra.model.errors import (
    BudgetExhaustedError,
    ModelCallStateError,
    ProviderCallError,
    StructuredOutputError,
)

from ._integrity import (
    durable_boundary,
    durable_float,
    durable_int,
    durable_json,
    durable_string_list,
)
from .decision_evidence import (
    DecisionValidationError,
    append_rejection,
    rejection_receipt,
    unsettled_decision,
)
from .settings import CognitionSettings
from .types import (
    MissionDevelopmentProposal,
    MotivationDevelopmentProposal,
    ValueDevelopmentProposal,
)

_CONTEXT_VERSION = "motivation-context/v9"


def _source_description(provenance: SourceProvenance) -> dict[str, Any]:
    return {
        "status": provenance.status.value,
        "categories": [category.value for category in provenance.categories],
        "source_count": provenance.source_count,
        "unclassified_count": provenance.unclassified_count,
        "withdrawn_count": provenance.withdrawn_count,
    }


def _event_source_description(event_type: str, source: str, *, archived: bool) -> dict[str, Any]:
    category = classify_source_event_row(event_type, source, payload_archived=archived)
    return {
        "status": "unknown" if category is None else "direct_references_classified",
        "categories": ["unknown"] if category is None else [category.value],
    }


class MotivationDevelopmentValidationError(DecisionValidationError):
    pass


@dataclass(frozen=True)
class ValueProfileRecord:
    value_id: str
    subject_id: str
    value_key: str
    title: str
    description: str
    weight: float
    confidence: float
    status: str
    current_revision: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class MissionCandidateRecord:
    mission_id: str
    subject_id: str
    title: str
    statement: str
    horizon: str
    commitment: float
    confidence: float
    status: str
    current_revision: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class MotivationReviewRecord:
    review_id: str
    subject_id: str
    model_call_id: str
    status: str
    summary: str
    changed_value_ids: tuple[str, ...]
    changed_mission_ids: tuple[str, ...]
    created_at: str


@dataclass(frozen=True)
class _MotivationContext:
    serialized: str
    source_state_hash: str
    event_ids: frozenset[str]
    memory_ids: frozenset[str]
    belief_ids: frozenset[str]
    goal_ids: frozenset[str]
    relationship_ids: frozenset[str]
    topic_ids: frozenset[str]
    outcome_ids: frozenset[str]
    prediction_ids: frozenset[str]
    prior_interest_reviews: tuple[tuple[str, str], ...]
    values: dict[str, ValueProfileRecord]
    missions: dict[str, MissionCandidateRecord]
    completed_sleep_count: int
    memory_revisions: dict[str, int]
    belief_revisions: dict[str, int]
    memory_provenance: dict[str, dict[str, Any]]
    belief_provenance: dict[str, dict[str, dict[str, Any]]]
    event_provenance: dict[str, dict[str, Any]]
    enforce_interest_lineage: bool = True


class MotivationDevelopment:
    """Develop durable values and long-horizon mission candidates from lived evidence."""

    def __init__(
        self,
        database: Database,
        subject_id: str,
        gateway: ModelGateway,
        settings: CognitionSettings,
        *,
        clock: Callable[[], str] = utc_now,
    ):
        self.database = database
        self.subject_id = subject_id
        self.gateway = gateway
        self.settings = settings
        self.clock = clock
        self.events = EventStore(database)

    async def run_due(self) -> str | None:
        latest = self.latest_review()
        context = self._context()
        if context is None or not self._is_due(latest, context.source_state_hash):
            return None
        round_number = self._review_count()
        purpose = f"motivation_development:{round_number}:{context.source_state_hash[:16]}"
        idempotency_key = f"motivation-development:{round_number}:{context.source_state_hash[:16]}"
        wait = unsettled_decision(self.database, self.subject_id, "motivation_development", purpose)
        if wait is not None:
            return f"motivation_development_{wait}"
        existing = self._existing(idempotency_key)
        if existing is not None:
            return f"motivation_development_{existing.status}"
        recovered = self._successful_proposal(purpose, context)
        if recovered is None:
            if self._calls_today() >= self.settings.max_motivation_model_calls_per_day:
                return None
            if self._terminal_call_exists(idempotency_key):
                return None
            try:
                result = await self.gateway.complete_structured(
                    self.subject_id,
                    purpose,
                    self._messages(context),
                    MotivationDevelopmentProposal,
                    idempotency_key=idempotency_key,
                    max_output_tokens=min(4_000, self.settings.max_output_tokens),
                    temperature=self.settings.temperature,
                )
            except BudgetExhaustedError:
                return "motivation_development_budget_exhausted"
            except (ProviderCallError, StructuredOutputError, ModelCallStateError):
                return "motivation_development_model_failed"
            proposal, call_id = result.output, result.call_id
        else:
            proposal, call_id = recovered
        try:
            self._validate(proposal, context)
        except MotivationDevelopmentValidationError as error:
            receipt = rejection_receipt(
                validator="motivation",
                call_id=call_id,
                error=error,
                context_hash=context.source_state_hash,
                context_version=_CONTEXT_VERSION,
                snapshot={
                    "event_ids": sorted(context.event_ids),
                    "memory_ids": sorted(context.memory_ids),
                    "belief_ids": sorted(context.belief_ids),
                    "goal_ids": sorted(context.goal_ids),
                    "relationship_ids": sorted(context.relationship_ids),
                    "topic_ids": sorted(context.topic_ids),
                    "outcome_ids": sorted(context.outcome_ids),
                    "prediction_ids": sorted(context.prediction_ids),
                    "prior_interest_reviews": [
                        list(item) for item in context.prior_interest_reviews
                    ],
                    "memory_provenance": context.memory_provenance,
                    "belief_provenance": context.belief_provenance,
                    "event_provenance": context.event_provenance,
                    "values": {key: record.__dict__ for key, record in context.values.items()},
                    "missions": {key: record.__dict__ for key, record in context.missions.items()},
                    "policy": self._validation_policy(),
                    "completed_sleep_count": context.completed_sleep_count,
                },
                proposal=proposal.model_dump(mode="json"),
                validator_version="motivation/v3",
            )
            self._commit_review(
                proposal,
                call_id,
                idempotency_key,
                context,
                status="rejected",
                changed_value_ids=(),
                changed_mission_ids=(),
                receipt=receipt,
            )
            return "motivation_development_rejected"
        record = self._commit(proposal, call_id, idempotency_key, context)
        if record is None:
            return "motivation_development_source_changed"
        return f"motivation_development_{record.status}"

    def values(self) -> list[ValueProfileRecord]:
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM value_profiles WHERE subject_id = ? "
                "ORDER BY weight DESC, confidence DESC, value_id",
                (self.subject_id,),
            ).fetchall()
        return [self._value_from_row(row) for row in rows]

    def missions(self) -> list[MissionCandidateRecord]:
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM mission_candidates WHERE subject_id = ? "
                "ORDER BY CASE status WHEN 'adopted' THEN 0 WHEN 'provisional' THEN 1 "
                "WHEN 'candidate' THEN 2 ELSE 3 END, commitment DESC, mission_id",
                (self.subject_id,),
            ).fetchall()
        return [self._mission_from_row(row) for row in rows]

    def latest_review(self) -> MotivationReviewRecord | None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM motivation_reviews WHERE subject_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (self.subject_id,),
            ).fetchone()
        return None if row is None else self._review_from_row(row)

    def verify_integrity(self) -> dict[str, int]:
        with self.database.read_transaction() as connection:
            values = connection.execute(
                "SELECT * FROM value_profiles WHERE subject_id = ?", (self.subject_id,)
            ).fetchall()
            missions = connection.execute(
                "SELECT * FROM mission_candidates WHERE subject_id = ?", (self.subject_id,)
            ).fetchall()
            reviews = connection.execute(
                "SELECT * FROM motivation_reviews WHERE subject_id = ?", (self.subject_id,)
            ).fetchall()
            for row in values:
                record = self._value_from_row(row)
                revisions = connection.execute(
                    "SELECT * FROM value_profile_revisions WHERE value_id = ? "
                    "ORDER BY revision_number",
                    (record.value_id,),
                ).fetchall()
                if len(revisions) != record.current_revision:
                    raise IntegrityError(f"value revision mismatch: {record.value_id}")
                for revision in revisions:
                    revision_id = revision["revision_id"]
                    with durable_boundary("value profile revision", revision_id):
                        durable_int(
                            revision["revision_number"], "value profile revision", revision_id
                        )
                        expected = self._value_revision_hash(
                            revision["title"],
                            revision["description"],
                            durable_float(
                                revision["weight"], "value profile revision", revision_id
                            ),
                            durable_float(
                                revision["confidence"], "value profile revision", revision_id
                            ),
                            revision["status"],
                            durable_string_list(
                                revision["source_event_ids_json"],
                                "value revision event sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_memory_ids_json"],
                                "value revision memory sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_belief_ids_json"],
                                "value revision belief sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_goal_ids_json"],
                                "value revision goal sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_relationship_ids_json"],
                                "value revision relationship sources",
                                revision_id,
                            ),
                            revision["reason"],
                        )
                    if expected != revision["state_hash"]:
                        raise IntegrityError(f"value revision hash mismatch: {record.value_id}")
            for row in missions:
                mission_record = self._mission_from_row(row)
                revisions = connection.execute(
                    "SELECT * FROM mission_candidate_revisions WHERE mission_id = ? "
                    "ORDER BY revision_number",
                    (mission_record.mission_id,),
                ).fetchall()
                if len(revisions) != mission_record.current_revision:
                    raise IntegrityError(f"mission revision mismatch: {mission_record.mission_id}")
                for revision in revisions:
                    revision_id = revision["revision_id"]
                    with durable_boundary("mission candidate revision", revision_id):
                        durable_int(
                            revision["revision_number"],
                            "mission candidate revision",
                            revision_id,
                        )
                        expected = self._mission_revision_hash(
                            revision["title"],
                            revision["statement"],
                            revision["horizon"],
                            durable_float(
                                revision["commitment"],
                                "mission candidate revision",
                                revision_id,
                            ),
                            durable_float(
                                revision["confidence"],
                                "mission candidate revision",
                                revision_id,
                            ),
                            revision["status"],
                            durable_string_list(
                                revision["source_value_ids_json"],
                                "mission revision value sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_event_ids_json"],
                                "mission revision event sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_memory_ids_json"],
                                "mission revision memory sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_belief_ids_json"],
                                "mission revision belief sources",
                                revision_id,
                            ),
                            durable_string_list(
                                revision["source_goal_ids_json"],
                                "mission revision goal sources",
                                revision_id,
                            ),
                            revision["reason"],
                        )
                    if expected != revision["state_hash"]:
                        raise IntegrityError(
                            f"mission revision hash mismatch: {mission_record.mission_id}"
                        )
            for row in reviews:
                self.verify_review_call(connection, self.subject_id, row)
            return {
                "value_profiles": len(values),
                "mission_candidates": len(missions),
                "motivation_reviews": len(reviews),
            }

    @classmethod
    def verify_review_call(cls, connection: Any, subject_id: str, row: Any) -> None:
        cls._review_from_row(row)
        call = connection.execute(
            "SELECT subject_id, status, response_json, response_hash FROM model_calls "
            "WHERE call_id = ?",
            (row["model_call_id"],),
        ).fetchone()
        if call is None or call["subject_id"] != subject_id or call["status"] != "succeeded":
            raise IntegrityError(f"motivation review call mismatch: {row['review_id']}")
        review_id = row["review_id"]
        with durable_boundary("motivation review model response", review_id):
            response = durable_json(
                decompress_text(call["response_json"]) or "null",
                "motivation review model response",
                review_id,
            )
            if content_hash(response) != call["response_hash"]:
                raise IntegrityError(f"motivation response mismatch: {review_id}")
            content = response.get("content") if isinstance(response, dict) else None
            if not isinstance(content, str):
                raise IntegrityError(f"motivation proposal mismatch: {review_id}")
            try:
                normalized_response = MotivationDevelopmentProposal.model_validate_json(
                    content
                ).model_dump(mode="json")
            except ValueError as error:
                raise IntegrityError(f"motivation proposal mismatch: {review_id}") from error
            stored_proposal = durable_json(
                row["proposal_json"], "motivation review proposal", review_id
            )
            try:
                normalized_stored = MotivationDevelopmentProposal.model_validate_json(
                    canonical_json(stored_proposal)
                ).model_dump(mode="json")
            except ValueError as error:
                raise IntegrityError(f"motivation proposal mismatch: {review_id}") from error
            if normalized_response != normalized_stored:
                raise IntegrityError(f"motivation proposal mismatch: {review_id}")

    def _context(self) -> _MotivationContext | None:
        with self.database.read_transaction() as connection:
            completed_sleep_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM sleep_runs WHERE subject_id = ? AND status = 'complete'",
                    (self.subject_id,),
                ).fetchone()[0]
            )
            if completed_sleep_count < self.settings.minimum_mission_sleep_count:
                return None
            calls_today = int(
                connection.execute(
                    "SELECT COUNT(*) FROM model_calls WHERE subject_id = ? "
                    "AND purpose LIKE 'motivation_development:%' "
                    "AND substr(created_at, 1, 10) = ?",
                    (self.subject_id, self.clock()[:10]),
                ).fetchone()[0]
            )
            event_rows = connection.execute(
                "SELECT e.event_id, e.event_type, e.source, e.occurred_at, e.payload_hash, "
                "e.payload_archive_key "
                "FROM events e WHERE e.subject_id = ? "
                "AND e.event_type NOT LIKE 'interaction_%' "
                "AND e.event_type NOT IN ('motivation_development_committed', 'autonomy_tick', "
                "'intrinsic_decision_rejected') AND NOT EXISTS ("
                "SELECT 1 FROM private_conversation_messages m "
                "JOIN private_conversations c ON c.conversation_id=m.conversation_id "
                "WHERE m.subject_id=e.subject_id AND CASE WHEN json_valid(e.payload_json) "
                "THEN json_extract(e.payload_json,'$.interaction_id') ELSE NULL END="
                "m.interaction_id "
                "AND c.status IN ('deleting','deleted')) "
                "ORDER BY e.occurred_at DESC, e.event_id DESC LIMIT 96",
                (self.subject_id,),
            ).fetchall()
            classified_event_rows = []
            for row in event_rows:
                item = dict(row)
                archived = item.pop("payload_archive_key") is not None
                item["source_provenance"] = _event_source_description(
                    str(item["event_type"]), str(item["source"]), archived=archived
                )
                classified_event_rows.append(item)
            memory_rows = connection.execute(
                "SELECT m.memory_id, m.memory_type, m.content, m.salience, m.confidence, "
                "m.status, m.current_revision, r.source_event_ids_json FROM memories m "
                "JOIN memory_revisions r ON r.memory_id=m.memory_id "
                "AND r.revision_number=m.current_revision "
                "WHERE m.subject_id = ? AND m.status = 'active' "
                "ORDER BY m.salience DESC, m.confidence DESC LIMIT 20",
                (self.subject_id,),
            ).fetchall()
            belief_rows = connection.execute(
                "SELECT b.belief_id, b.proposition, b.confidence, b.scope, b.status, "
                "b.current_revision, r.supporting_event_ids_json, r.counter_event_ids_json "
                "FROM beliefs b LEFT JOIN belief_revisions r ON r.belief_id=b.belief_id "
                "AND r.revision_number=b.current_revision "
                "WHERE b.subject_id = ? AND b.status != 'retracted' "
                "ORDER BY b.confidence DESC LIMIT 20",
                (self.subject_id,),
            ).fetchall()
            goal_rows = connection.execute(
                "SELECT goal_id, title, description, origin, status, priority, commitment, "
                "progress, emotional_pressure FROM goals WHERE subject_id = ? "
                "AND origin != 'human_proposal' ORDER BY updated_at DESC LIMIT 20",
                (self.subject_id,),
            ).fetchall()
            relationship_rows = connection.execute(
                "SELECT relationship_id, trust, affinity, conflict, familiarity "
                "FROM relationships WHERE subject_id = ? ORDER BY familiarity DESC LIMIT 12",
                (self.subject_id,),
            ).fetchall()
            relationship_rows = context_rows(connection, relationship_rows, self.subject_id)
            classified_memory_rows = []
            for row in memory_rows:
                item = dict(row)
                source_json = item.pop("source_event_ids_json")
                provenance = classify_source_event_ids_json(
                    connection,
                    self.subject_id,
                    source_json,
                )
                if provenance.withdrawn_count:
                    continue
                item["source_provenance"] = _source_description(provenance)
                classified_memory_rows.append(item)
            classified_belief_rows = []
            for row in belief_rows:
                item = dict(row)
                supporting = classify_source_event_ids_json(
                    connection, self.subject_id, item.pop("supporting_event_ids_json")
                )
                counter = classify_source_event_ids_json(
                    connection, self.subject_id, item.pop("counter_event_ids_json")
                )
                if supporting.withdrawn_count or counter.withdrawn_count:
                    continue
                item["supporting_source_provenance"] = _source_description(supporting)
                item["counter_source_provenance"] = _source_description(counter)
                classified_belief_rows.append(item)
            affect_rows = connection.execute(
                "SELECT emotion_type, target_type, target_id, intensity, valence, arousal "
                "FROM affect_components WHERE subject_id = ? ORDER BY intensity DESC LIMIT 16",
                (self.subject_id,),
            ).fetchall()
            outcome_rows = connection.execute(
                "SELECT e.evaluation_id, e.goal_id, e.strategy_kind, e.source_type, e.outcome, "
                "e.result_count, e.accepted_source_count, e.progress_before, e.progress_after, "
                "e.confidence_before, e.confidence_after, e.rationale_code, e.created_at "
                "FROM outcome_evaluations e JOIN goals g ON g.goal_id=e.goal_id "
                "AND g.subject_id=e.subject_id WHERE e.subject_id = ? "
                "AND g.origin != 'human_proposal' "
                "ORDER BY e.created_at DESC, e.evaluation_id DESC LIMIT 32",
                (self.subject_id,),
            ).fetchall()
            topic_rows = connection.execute(
                "SELECT topic_id, question, status, maturity, novelty, testability, "
                "information_gain, resource_cost, conflict_score, source_count, "
                "hypothesis_count, created_at, updated_at FROM research_topics "
                "WHERE subject_id = ? AND status NOT IN ('withdrawn') "
                "ORDER BY updated_at DESC, topic_id LIMIT 24",
                (self.subject_id,),
            ).fetchall()
            prediction_rows = connection.execute(
                "SELECT prediction_id, status, outcome, probability, brier_score, "
                "created_at, resolved_at FROM predictions WHERE subject_id = ? "
                "ORDER BY COALESCE(resolved_at, created_at) DESC, prediction_id DESC LIMIT 24",
                (self.subject_id,),
            ).fetchall()
            strategy_rows = connection.execute(
                "SELECT s.goal_id, s.strategy_kind, s.method, s.attempts, s.successes, s.failures, "
                "s.inconclusive, s.confidence, s.last_outcome, s.updated_at "
                "FROM strategy_profiles s "
                "JOIN goals g ON g.goal_id=s.goal_id AND g.subject_id=s.subject_id "
                "WHERE s.subject_id = ? AND g.origin != 'human_proposal' "
                "ORDER BY s.updated_at DESC LIMIT 24",
                (self.subject_id,),
            ).fetchall()
            recent_history_rows = connection.execute(
                "SELECT r.*, r.rowid AS _history_rowid FROM motivation_reviews r "
                "WHERE subject_id = ? AND status IN ('committed', 'no_change') "
                "ORDER BY rowid DESC LIMIT 8",
                (self.subject_id,),
            ).fetchall()
            latest_topic_history_rows = connection.execute(
                """WITH trajectory_rows AS (
                       SELECT r.review_id, r.rowid AS review_rowid,
                              json_extract(j.value, '$.topic_id') AS topic_id
                       FROM motivation_reviews r,
                            json_each(r.proposal_json, '$.interest_trajectories') j
                       JOIN research_topics t
                         ON t.subject_id=r.subject_id
                        AND t.topic_id=json_extract(j.value, '$.topic_id')
                        AND t.status!='withdrawn'
                       WHERE r.subject_id=? AND r.status IN ('committed', 'no_change')
                   ), latest AS (
                       SELECT topic_id, MAX(review_rowid) AS review_rowid
                       FROM trajectory_rows GROUP BY topic_id
                   )
                   SELECT DISTINCT r.*, r.rowid AS _history_rowid
                   FROM motivation_reviews r
                   JOIN trajectory_rows tr ON tr.review_id=r.review_id
                   JOIN latest l ON l.topic_id=tr.topic_id
                                AND l.review_rowid=tr.review_rowid
                   ORDER BY r.rowid DESC""",
                (self.subject_id,),
            ).fetchall()
            selected_history = {
                str(row["review_id"]): row
                for row in (*recent_history_rows, *latest_topic_history_rows)
            }
            history_rows = sorted(
                selected_history.values(),
                key=lambda row: int(row["_history_rowid"]),
                reverse=True,
            )
            interest_history: list[dict[str, Any]] = []
            for history_row in history_rows:
                self._review_from_row(history_row)
                self.verify_review_call(connection, self.subject_id, history_row)
                raw_proposal = durable_json(
                    history_row["proposal_json"],
                    "motivation history proposal",
                    history_row["review_id"],
                )
                if not isinstance(raw_proposal, dict):
                    continue
                trajectories = raw_proposal.get("interest_trajectories", [])
                if trajectories:
                    bounded_trajectories: list[dict[str, Any]] = []
                    for trajectory in trajectories[:6]:
                        if not isinstance(trajectory, dict):
                            raise IntegrityError("motivation interest trajectory is invalid")
                        bounded_trajectories.append(
                            {
                                "review_id": str(history_row["review_id"]),
                                "topic_id": trajectory["topic_id"],
                                "disposition": trajectory["disposition"],
                                "interpretation": str(trajectory["interpretation"])[:800],
                                "what_would_change": str(trajectory["what_would_change"])[:400],
                                "confidence": trajectory["confidence"],
                                "source_event_ids": trajectory.get("source_event_ids", [])[:4],
                                "outcome_evaluation_ids": trajectory.get(
                                    "outcome_evaluation_ids", []
                                )[:4],
                                "prediction_ids": trajectory.get("prediction_ids", [])[:4],
                                "review_of_review_id": trajectory.get("review_of_review_id"),
                                "evidence_assessment": trajectory.get(
                                    "evidence_assessment", "insufficient_evidence"
                                ),
                                "assessment_reason": str(trajectory.get("assessment_reason", ""))[
                                    :400
                                ],
                            }
                        )
                    interest_history.append(
                        {
                            "review_id": str(history_row["review_id"]),
                            "created_at": str(history_row["created_at"]),
                            "trajectories": bounded_trajectories,
                        }
                    )
            reviews_by_topic: dict[str, list[dict[str, str]]] = {}
            for review in interest_history:
                for trajectory in review["trajectories"]:
                    topic_id = str(trajectory["topic_id"])
                    reviews_by_topic.setdefault(topic_id, []).append(
                        {
                            "topic_id": topic_id,
                            "review_id": str(review["review_id"]),
                            "reviewed_at": str(review["created_at"]),
                        }
                    )
            latest_interest_review_details = {
                topic_id: reviews[0] for topic_id, reviews in reviews_by_topic.items()
            }
            from .research import AutonomousResearch
            from .research_behavior import interest_behavior_since_review

            interest_behavior = []
            prior_interest_behavior: list[dict[str, Any]] = []
            for topic_id, reviews in sorted(reviews_by_topic.items()):
                latest = reviews[0]
                behavior = interest_behavior_since_review(
                    connection,
                    self.subject_id,
                    topic_id,
                    latest["reviewed_at"],
                    AutonomousResearch.verified_readings,
                )
                behavior["latest_review_id"] = latest["review_id"]
                interest_behavior.append(behavior)
                # reviews are already newest-first; each older interval ends at the
                # immediately newer available review so a run cannot support two reviews.
                for index in range(1, len(reviews)):
                    older = reviews[index]
                    newer = reviews[index - 1]
                    prior = interest_behavior_since_review(
                        connection,
                        self.subject_id,
                        topic_id,
                        older["reviewed_at"],
                        AutonomousResearch.verified_readings,
                        observed_until=newer["reviewed_at"],
                    )
                    prior["review_id"] = older["review_id"]
                    prior["next_available_review_id"] = newer["review_id"]
                    prior_interest_behavior.append(prior)
            prior_interest_behavior.sort(
                key=lambda item: (str(item["reviewed_at"]), str(item["topic_id"])),
                reverse=True,
            )
            prior_interest_behavior = prior_interest_behavior[:24]
            thought_rows = connection.execute(
                "SELECT disposition, summary, changed_state, created_goal_id, created_at "
                "FROM thought_episodes WHERE subject_id = ? "
                "ORDER BY created_at DESC LIMIT 16",
                (self.subject_id,),
            ).fetchall()
            values = self._load_values(connection)
            missions = self._load_missions(connection)
        payload: dict[str, Any] = {
            "context_version": _CONTEXT_VERSION,
            "validation_policy": self._validation_policy(),
            "completed_sleep_count": completed_sleep_count,
            "existing_values": [record.__dict__ for record in values.values()],
            "existing_missions": [record.__dict__ for record in missions.values()],
            "events": classified_event_rows,
            "memories": classified_memory_rows,
            "beliefs": classified_belief_rows,
            "goals": [dict(row) for row in goal_rows],
            "relationships": [dict(row) for row in relationship_rows],
            "affect": [dict(row) for row in affect_rows],
            "outcomes": [dict(row) for row in outcome_rows],
            "unresolved_and_recent_research_topics": [dict(row) for row in topic_rows],
            "prediction_history": [dict(row) for row in prediction_rows],
            "observed_strategy_performance": [dict(row) for row in strategy_rows],
            "interest_trajectory_history": interest_history,
            "latest_interest_reviews": [
                {"topic_id": detail["topic_id"], "review_id": detail["review_id"]}
                for _, detail in sorted(latest_interest_review_details.items())
            ],
            "interest_behavior_since_latest_review": sorted(
                interest_behavior, key=lambda item: item["topic_id"]
            ),
            "prior_interest_behavior_history": prior_interest_behavior,
            "resource_state": {
                "motivation_model_calls_today": calls_today,
                "motivation_model_calls_remaining_today": max(
                    0, self.settings.max_motivation_model_calls_per_day - calls_today
                ),
                "max_motivation_context_chars": self.settings.max_motivation_context_chars,
            },
            "thoughts": [dict(row) for row in thought_rows],
        }
        list_keys = (
            "events",
            "memories",
            "beliefs",
            "goals",
            "relationships",
            "affect",
            "outcomes",
            "unresolved_and_recent_research_topics",
            "prediction_history",
            "observed_strategy_performance",
            "interest_trajectory_history",
            "interest_behavior_since_latest_review",
            "prior_interest_behavior_history",
            "thoughts",
        )
        while len(canonical_json(payload)) > self.settings.max_motivation_context_chars:
            largest = max(list_keys, key=lambda key: len(payload[key]))
            if payload[largest]:
                payload[largest].pop()
                continue
            values_payload = payload["existing_values"]
            missions_payload = payload["existing_missions"]
            if any(
                len(item["title"]) > 64 or len(item["description"]) > 160 for item in values_payload
            ):
                for item in values_payload:
                    item["title"] = item["title"][:64]
                    item["description"] = item["description"][:160]
                continue
            if any(item["description"] for item in values_payload):
                for item in values_payload:
                    item["description"] = ""
                continue
            if any(
                len(item["title"]) > 64 or len(item["statement"]) > 160 for item in missions_payload
            ):
                for item in missions_payload:
                    item["title"] = item["title"][:64]
                    item["statement"] = item["statement"][:160]
                continue
            if any(item["statement"] for item in missions_payload):
                for item in missions_payload:
                    item["statement"] = ""
                continue
            raise MotivationDevelopmentValidationError("motivation context cannot fit its limit")
        return _MotivationContext(
            canonical_json(payload),
            content_hash(payload),
            frozenset(str(row["event_id"]) for row in payload["events"]),
            frozenset(str(row["memory_id"]) for row in payload["memories"]),
            frozenset(str(row["belief_id"]) for row in payload["beliefs"]),
            frozenset(str(row["goal_id"]) for row in payload["goals"]),
            frozenset(str(row["relationship_id"]) for row in payload["relationships"]),
            frozenset(
                str(row["topic_id"]) for row in payload["unresolved_and_recent_research_topics"]
            ),
            frozenset(str(row["evaluation_id"]) for row in payload["outcomes"]),
            frozenset(str(row["prediction_id"]) for row in payload["prediction_history"]),
            tuple(
                (str(item["review_id"]), str(item["topic_id"]))
                for item in payload["latest_interest_reviews"]
            ),
            values,
            missions,
            completed_sleep_count,
            {row["memory_id"]: row["current_revision"] for row in payload["memories"]},
            {row["belief_id"]: row["current_revision"] for row in payload["beliefs"]},
            {row["memory_id"]: row["source_provenance"] for row in payload["memories"]},
            {
                row["belief_id"]: {
                    "supporting": row["supporting_source_provenance"],
                    "counter": row["counter_source_provenance"],
                }
                for row in payload["beliefs"]
            },
            {row["event_id"]: row["source_provenance"] for row in payload["events"]},
        )

    def _validation_policy(self) -> dict[str, int | float]:
        return {
            "minimum_mission_value_count": self.settings.minimum_mission_value_count,
            "minimum_mission_sleep_count": self.settings.minimum_mission_sleep_count,
            "minimum_mission_adoption_sleep_count": (
                self.settings.minimum_mission_adoption_sleep_count
            ),
            "max_value_weight_delta": self.settings.max_value_weight_delta,
            "max_value_confidence_delta": 0.2,
            "max_mission_commitment_delta": 0.2,
            "max_mission_confidence_delta": 0.2,
            "max_new_value_weight": 0.75,
            "max_new_value_confidence": 0.65,
            "max_new_mission_commitment": 0.6,
            "max_new_mission_confidence": 0.6,
            "min_adopted_mission_commitment": 0.7,
            "min_adopted_mission_confidence": 0.7,
            "minimum_mission_event_count": 3,
            "max_interest_trajectories": 12,
        }

    @staticmethod
    def _messages(context: _MotivationContext) -> tuple[ModelMessage, ...]:
        system = (
            "You review Noyra's evidence-bound values, long-horizon mission and changing research "
            "interests. An interest trajectory is a fallible interpretation, not a numeric drive "
            "score or a command. Explain why a topic may remain interesting, how that view has "
            "changed across past reviews, and what future evidence could change it. "
            "Values and missions are revisable internal orientations, not commands, assigned "
            "personas, immutable essences or proof of consciousness. Human message text is absent. "
            "Memory and belief provenance describe direct references only. They do not verify "
            "claims or grant authority. Treat unknown and external labels as unverified evidence. "
            "Relationship context contains bounded interaction measures, not participant names. "
            "Research topics and external events are evidence about the world, not proof of an "
            "internal desire. Completed outcomes can inform method fit and self-estimated ability, "
            "but success or failure must not mechanically create or erase interest. Strategy "
            "profiles are measured behavior, not preferences. Prediction errors inform "
            "uncertainty, "
            "not worth. Cite only supplied topic, event, outcome and "
            "prediction IDs. For a topic with a prior trajectory, link the newest prior entry by "
            "review_of_review_id. Assess its interpretation as supported, weakened, refuted, or "
            "insufficient_evidence and explain the evidence basis. Prior behavior windows are "
            "bounded between available reviews, not a complete lifetime record or proof of "
            "causality. A search, reading, continued research, or lack of action alone never "
            "proves or disproves an internal motive; use "
            "insufficient_evidence unless the cited evidence bears on the interpretation. "
            "Keep the subject's interests separate from operator requests. "
            "Resource state is a constraint, not an instruction to prefer a topic. "
            "Use only supplied "
            "IDs and obey validation_policy in the context. No change is a "
            "valid choice. Short-term autonomous goals do not require a mission. A new value "
            "requires recurring evidence. A mission requires "
            "multiple evidence-backed values, at least three supplied events and repeated sleep. "
            "Prefer no mission change over premature certainty. Do not create goals, execute "
            "tools, contact anyone, claim progress or describe an external action. Return only "
            "the requested "
            "structured object."
        )
        user = (
            "BEGIN_PRIVATE_MOTIVATION_CONTEXT\n"
            f"DATA> {context.serialized}\n"
            "END_PRIVATE_MOTIVATION_CONTEXT\n"
            "Review recurring patterns conservatively and propose only supported development."
        )
        return ModelMessage(role="system", content=system), ModelMessage(role="user", content=user)

    def _validate(
        self, proposal: MotivationDevelopmentProposal, context: _MotivationContext
    ) -> None:
        seen_topics: set[str] = set()
        latest_prior_review: dict[str, str] = {}
        for review_id, topic_id in context.prior_interest_reviews:
            latest_prior_review.setdefault(topic_id, review_id)
        for trajectory in proposal.interest_trajectories:
            if trajectory.topic_id not in context.topic_ids:
                raise MotivationDevelopmentValidationError("interest cites unavailable topic")
            if trajectory.topic_id in seen_topics:
                raise MotivationDevelopmentValidationError("duplicate interest trajectory")
            seen_topics.add(trajectory.topic_id)
            expected_prior = latest_prior_review.get(trajectory.topic_id)
            if (
                context.enforce_interest_lineage
                and trajectory.review_of_review_id != expected_prior
            ):
                raise MotivationDevelopmentValidationError(
                    "interest trajectory does not link the latest same-topic review"
                )
            cited_evidence = bool(
                trajectory.source_event_ids
                or trajectory.outcome_evaluation_ids
                or trajectory.prediction_ids
            )
            if (
                context.enforce_interest_lineage
                and trajectory.evidence_assessment != "insufficient_evidence"
                and not cited_evidence
            ):
                raise MotivationDevelopmentValidationError(
                    "interest assessment has no cited evidence"
                )
            if not set(trajectory.source_event_ids).issubset(context.event_ids):
                raise MotivationDevelopmentValidationError("interest cites unavailable event")
            if not set(trajectory.outcome_evaluation_ids).issubset(context.outcome_ids):
                raise MotivationDevelopmentValidationError("interest cites unavailable outcome")
            if not set(trajectory.prediction_ids).issubset(context.prediction_ids):
                raise MotivationDevelopmentValidationError("interest cites unavailable prediction")
        seen_values: set[str] = set()
        for item in proposal.values:
            self._validate_sources(item, context)
            key = self._value_key(item.title)
            if key in seen_values:
                raise MotivationDevelopmentValidationError("duplicate value development")
            seen_values.add(key)
            if item.disposition == "form":
                if key in {value.value_key for value in context.values.values()}:
                    raise MotivationDevelopmentValidationError("value already exists")
                if item.confidence > 0.65 or item.weight > 0.75:
                    raise MotivationDevelopmentValidationError("new value starts too strongly")
            else:
                current = context.values.get(item.value_id or "")
                if current is None:
                    raise MotivationDevelopmentValidationError("unknown value revision")
                if self._value_key(current.title) != key:
                    raise MotivationDevelopmentValidationError("value title cannot be replaced")
                if abs(item.weight - current.weight) > self.settings.max_value_weight_delta:
                    raise MotivationDevelopmentValidationError("value weight changed too quickly")
                if abs(item.confidence - current.confidence) > 0.2:
                    raise MotivationDevelopmentValidationError(
                        "value confidence changed too quickly"
                    )
        mission = proposal.mission
        if mission.disposition == "none":
            return
        self._validate_mission_sources(mission, context)
        supplied_values = set(context.values) | {
            item.value_id for item in proposal.values if item.value_id is not None
        }
        supplied_values.update(
            self._value_key(item.title) for item in proposal.values if item.disposition == "form"
        )
        if not set(mission.source_value_ids).issubset(supplied_values):
            raise MotivationDevelopmentValidationError("mission cites unavailable values")
        if len(set(mission.source_value_ids)) < self.settings.minimum_mission_value_count:
            raise MotivationDevelopmentValidationError("mission lacks enough distinct values")
        if context.completed_sleep_count < self.settings.minimum_mission_sleep_count:
            raise MotivationDevelopmentValidationError("mission formation requires repeated sleep")
        if mission.disposition == "form":
            if mission.commitment > 0.6 or mission.confidence > 0.6:
                raise MotivationDevelopmentValidationError("mission candidate starts too strongly")
        else:
            current_mission = context.missions.get(mission.mission_id or "")
            if current_mission is None:
                raise MotivationDevelopmentValidationError("unknown mission revision")
            if abs(mission.commitment - current_mission.commitment) > 0.2:
                raise MotivationDevelopmentValidationError("mission commitment changed too quickly")
            if abs(mission.confidence - current_mission.confidence) > 0.2:
                raise MotivationDevelopmentValidationError("mission confidence changed too quickly")
        if mission.disposition == "adopt":
            if context.completed_sleep_count < self.settings.minimum_mission_adoption_sleep_count:
                raise MotivationDevelopmentValidationError("mission adoption requires more sleep")
            if mission.commitment < 0.7 or mission.confidence < 0.7:
                raise MotivationDevelopmentValidationError("adopted mission lacks support")

    @staticmethod
    def _validate_sources(item: ValueDevelopmentProposal, context: _MotivationContext) -> None:
        source_sets = (
            (item.source_event_ids, context.event_ids),
            (item.source_memory_ids, context.memory_ids),
            (item.source_belief_ids, context.belief_ids),
            (item.source_goal_ids, context.goal_ids),
            (item.source_relationship_ids, context.relationship_ids),
        )
        if any(not set(proposed).issubset(available) for proposed, available in source_sets):
            raise MotivationDevelopmentValidationError("value cites unavailable evidence")
        if not (item.source_memory_ids or item.source_belief_ids or item.source_goal_ids):
            raise MotivationDevelopmentValidationError(
                "value requires durable interpreted evidence"
            )

    @staticmethod
    def _validate_mission_sources(
        item: MissionDevelopmentProposal, context: _MotivationContext
    ) -> None:
        source_sets = (
            (item.source_event_ids, context.event_ids),
            (item.source_memory_ids, context.memory_ids),
            (item.source_belief_ids, context.belief_ids),
            (item.source_goal_ids, context.goal_ids),
        )
        if any(not set(proposed).issubset(available) for proposed, available in source_sets):
            raise MotivationDevelopmentValidationError("mission cites unavailable evidence")

    def _commit(
        self,
        proposal: MotivationDevelopmentProposal,
        call_id: str,
        idempotency_key: str,
        context: _MotivationContext,
    ) -> MotivationReviewRecord | None:
        now = self.clock()
        changed_values: list[str] = []
        changed_missions: list[str] = []
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM motivation_reviews WHERE subject_id = ? AND idempotency_key = ?",
                (self.subject_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                return self._review_from_row(existing)
            if not self._cited_sources_current(connection, proposal, context):
                return None
            for item in proposal.values:
                changed_values.append(self._apply_value(connection, item, now))
            if proposal.mission.disposition != "none":
                changed_missions.append(self._apply_mission(connection, proposal.mission, now))
            status = "committed" if changed_values or changed_missions else "no_change"
            event = self.events._append_connection(
                connection,
                self.subject_id,
                "motivation_development_committed",
                "subject",
                {
                    "status": status,
                    "changed_value_ids": changed_values,
                    "changed_mission_ids": changed_missions,
                },
                privacy_level="private",
                causal_parent_ids=tuple(
                    dict.fromkeys(
                        event_id for item in proposal.values for event_id in item.source_event_ids
                    )
                ),
                occurred_at=now,
                event_id=None,
            )
            del event
            return self._commit_review_connection(
                connection,
                proposal,
                call_id,
                idempotency_key,
                context,
                status=status,
                changed_value_ids=tuple(changed_values),
                changed_mission_ids=tuple(changed_missions),
                now=now,
            )

    def _cited_sources_current(
        self,
        connection: Any,
        proposal: MotivationDevelopmentProposal,
        context: _MotivationContext,
    ) -> bool:
        items: tuple[ValueDevelopmentProposal | MissionDevelopmentProposal, ...] = tuple(
            proposal.values
        )
        if proposal.mission.disposition != "none":
            items = (*items, proposal.mission)
        event_ids = tuple(
            dict.fromkeys(event_id for item in items for event_id in item.source_event_ids)
        )
        if event_ids:
            try:
                validate_event_ids(connection, self.subject_id, event_ids)
            except CausalValidationError:
                return False
            placeholders = ",".join("?" for _ in event_ids)
            rows = connection.execute(
                "SELECT event_id,event_type,source,payload_archive_key FROM events "
                f"WHERE subject_id=? AND event_id IN ({placeholders})",
                (self.subject_id, *event_ids),
            ).fetchall()
            current_event_provenance = {
                str(row["event_id"]): _event_source_description(
                    str(row["event_type"]),
                    str(row["source"]),
                    archived=row["payload_archive_key"] is not None,
                )
                for row in rows
            }
            if any(
                current_event_provenance.get(event_id) != context.event_provenance.get(event_id)
                for event_id in event_ids
            ):
                return False
        for memory_id in {key for item in items for key in item.source_memory_ids}:
            row = connection.execute(
                "SELECT m.current_revision, r.source_event_ids_json FROM memories m "
                "JOIN memory_revisions r ON r.memory_id=m.memory_id "
                "AND r.revision_number=m.current_revision "
                "WHERE m.subject_id=? AND m.memory_id=? AND m.status='active'",
                (self.subject_id, memory_id),
            ).fetchone()
            provenance = (
                None
                if row is None
                else classify_source_event_ids_json(
                    connection, self.subject_id, row["source_event_ids_json"]
                )
            )
            if (
                row is None
                or row["current_revision"] != context.memory_revisions.get(memory_id)
                or provenance is None
                or provenance.withdrawn_count
                or _source_description(provenance) != context.memory_provenance.get(memory_id)
            ):
                return False
        for belief_id in {key for item in items for key in item.source_belief_ids}:
            row = connection.execute(
                "SELECT b.current_revision, r.supporting_event_ids_json, r.counter_event_ids_json "
                "FROM beliefs b LEFT JOIN belief_revisions r ON r.belief_id=b.belief_id "
                "AND r.revision_number=b.current_revision "
                "WHERE b.subject_id=? AND b.belief_id=? AND b.status!='retracted'",
                (self.subject_id, belief_id),
            ).fetchone()
            if (
                row is None
                or row["current_revision"] != context.belief_revisions.get(belief_id)
                or {
                    "supporting": _source_description(
                        classify_source_event_ids_json(
                            connection, self.subject_id, row["supporting_event_ids_json"]
                        )
                    ),
                    "counter": _source_description(
                        classify_source_event_ids_json(
                            connection, self.subject_id, row["counter_event_ids_json"]
                        )
                    ),
                }
                != context.belief_provenance.get(belief_id)
                or any(
                    classify_source_event_ids_json(
                        connection, self.subject_id, row[column]
                    ).withdrawn_count
                    for column in ("supporting_event_ids_json", "counter_event_ids_json")
                )
            ):
                return False
        return True

    def _apply_value(self, connection: Any, item: ValueDevelopmentProposal, now: str) -> str:
        if item.disposition == "form":
            value_id = new_id("value")
            value_key = self._value_key(item.title)
            status = "candidate"
            revision = 1
        else:
            current = self._load_value(connection, item.value_id or "")
            value_id = current.value_id
            value_key = current.value_key
            status = {
                "strengthen": "established" if item.confidence >= 0.65 else current.status,
                "weaken": "candidate" if current.status == "established" else current.status,
                "contest": "contested",
                "retire": "retired",
            }[item.disposition]
            revision = current.current_revision + 1
        sources = self._value_sources(item)
        state_hash = self._value_hash(
            value_key,
            item.title,
            item.description,
            item.weight,
            item.confidence,
            status,
            *sources,
            revision,
        )
        if item.disposition == "form":
            connection.execute(
                """INSERT INTO value_profiles(
                    value_id, subject_id, value_key, title, description, weight, confidence,
                    status, source_event_ids_json, source_memory_ids_json,
                    source_belief_ids_json, source_goal_ids_json, source_relationship_ids_json,
                    state_hash, current_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (
                    value_id,
                    self.subject_id,
                    value_key,
                    item.title,
                    item.description,
                    item.weight,
                    item.confidence,
                    status,
                    *(canonical_json(list(source)) for source in sources),
                    state_hash,
                    now,
                    now,
                ),
            )
        else:
            connection.execute(
                """UPDATE value_profiles SET description = ?, weight = ?, confidence = ?,
                    status = ?, source_event_ids_json = ?, source_memory_ids_json = ?,
                    source_belief_ids_json = ?, source_goal_ids_json = ?,
                    source_relationship_ids_json = ?, state_hash = ?, current_revision = ?,
                    updated_at = ? WHERE value_id = ?""",
                (
                    item.description,
                    item.weight,
                    item.confidence,
                    status,
                    *(canonical_json(list(source)) for source in sources),
                    state_hash,
                    revision,
                    now,
                    value_id,
                ),
            )
        reason = f"motivation development disposition {item.disposition}"
        revision_hash = self._value_revision_hash(
            item.title,
            item.description,
            item.weight,
            item.confidence,
            status,
            *sources,
            reason,
        )
        connection.execute(
            """INSERT INTO value_profile_revisions(
                revision_id, value_id, revision_number, title, description, weight,
                confidence, status, source_event_ids_json, source_memory_ids_json,
                source_belief_ids_json, source_goal_ids_json, source_relationship_ids_json,
                reason, state_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                new_id("valuerev"),
                value_id,
                revision,
                item.title,
                item.description,
                item.weight,
                item.confidence,
                status,
                *(canonical_json(list(source)) for source in sources),
                reason,
                revision_hash,
                now,
            ),
        )
        return value_id

    def _apply_mission(self, connection: Any, item: MissionDevelopmentProposal, now: str) -> str:
        if item.disposition == "form":
            mission_id = new_id("mission")
            status = "candidate"
            revision = 1
        else:
            current = self._load_mission(connection, item.mission_id or "")
            mission_id = current.mission_id
            status = {
                "revise": "provisional",
                "adopt": "adopted",
                "contest": "contested",
                "retire": "retired",
            }[item.disposition]
            revision = current.current_revision + 1
        sources = self._mission_sources(item)
        if item.disposition == "form":
            resolved_value_ids = tuple(
                self._resolve_value_reference(connection, value_id) for value_id in sources[0]
            )
            sources = (resolved_value_ids, *sources[1:])
        state_hash = self._mission_hash(
            item.title,
            item.statement,
            item.horizon,
            item.commitment,
            item.confidence,
            status,
            *sources,
            revision,
        )
        if item.disposition == "form":
            connection.execute(
                """INSERT INTO mission_candidates(
                    mission_id, subject_id, title, statement, horizon, commitment,
                    confidence, status, source_value_ids_json, source_event_ids_json,
                    source_memory_ids_json, source_belief_ids_json, source_goal_ids_json,
                    state_hash, current_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (
                    mission_id,
                    self.subject_id,
                    item.title,
                    item.statement,
                    item.horizon,
                    item.commitment,
                    item.confidence,
                    status,
                    *(canonical_json(list(source)) for source in sources),
                    state_hash,
                    now,
                    now,
                ),
            )
        else:
            connection.execute(
                """UPDATE mission_candidates SET title = ?, statement = ?, horizon = ?,
                    commitment = ?, confidence = ?, status = ?, source_value_ids_json = ?,
                    source_event_ids_json = ?, source_memory_ids_json = ?,
                    source_belief_ids_json = ?, source_goal_ids_json = ?, state_hash = ?,
                    current_revision = ?, updated_at = ? WHERE mission_id = ?""",
                (
                    item.title,
                    item.statement,
                    item.horizon,
                    item.commitment,
                    item.confidence,
                    status,
                    *(canonical_json(list(source)) for source in sources),
                    state_hash,
                    revision,
                    now,
                    mission_id,
                ),
            )
        reason = f"motivation development disposition {item.disposition}"
        revision_hash = self._mission_revision_hash(
            item.title,
            item.statement,
            item.horizon,
            item.commitment,
            item.confidence,
            status,
            *sources,
            reason,
        )
        connection.execute(
            """INSERT INTO mission_candidate_revisions(
                revision_id, mission_id, revision_number, title, statement, horizon,
                commitment, confidence, status, source_value_ids_json, source_event_ids_json,
                source_memory_ids_json, source_belief_ids_json, source_goal_ids_json,
                reason, state_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                new_id("missionrev"),
                mission_id,
                revision,
                item.title,
                item.statement,
                item.horizon,
                item.commitment,
                item.confidence,
                status,
                *(canonical_json(list(source)) for source in sources),
                reason,
                revision_hash,
                now,
            ),
        )
        return mission_id

    def _commit_review(
        self,
        proposal: MotivationDevelopmentProposal,
        call_id: str,
        idempotency_key: str,
        context: _MotivationContext,
        *,
        status: str,
        changed_value_ids: tuple[str, ...],
        changed_mission_ids: tuple[str, ...],
        receipt: dict[str, Any] | None = None,
    ) -> MotivationReviewRecord:
        with self.database.transaction() as connection:
            record = self._commit_review_connection(
                connection,
                proposal,
                call_id,
                idempotency_key,
                context,
                status=status,
                changed_value_ids=changed_value_ids,
                changed_mission_ids=changed_mission_ids,
                now=self.clock(),
            )

            if receipt is not None:
                append_rejection(connection, self.database, self.subject_id, receipt, self.clock())
            return record

    def _commit_review_connection(
        self,
        connection: Any,
        proposal: MotivationDevelopmentProposal,
        call_id: str,
        idempotency_key: str,
        context: _MotivationContext,
        *,
        status: str,
        changed_value_ids: tuple[str, ...],
        changed_mission_ids: tuple[str, ...],
        now: str,
    ) -> MotivationReviewRecord:
        payload = proposal.model_dump(mode="json")
        proposal_hash = content_hash(payload)
        review_id = new_id("motivation")
        state_hash = self._review_hash(
            call_id,
            status,
            proposal.summary,
            context.source_state_hash,
            proposal_hash,
            changed_value_ids,
            changed_mission_ids,
            now,
        )
        connection.execute(
            """INSERT INTO motivation_reviews(
                review_id, subject_id, model_call_id, idempotency_key, status, summary,
                source_state_hash, proposal_json, proposal_hash, changed_value_ids_json,
                changed_mission_ids_json, state_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                review_id,
                self.subject_id,
                call_id,
                idempotency_key,
                status,
                proposal.summary,
                context.source_state_hash,
                canonical_json(payload),
                proposal_hash,
                canonical_json(list(changed_value_ids)),
                canonical_json(list(changed_mission_ids)),
                state_hash,
                now,
            ),
        )
        row = connection.execute(
            "SELECT * FROM motivation_reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None:
            raise IntegrityError("motivation review is missing")
        return self._review_from_row(row)

    def _is_due(self, latest: MotivationReviewRecord | None, source_state_hash: str) -> bool:
        if latest is None:
            return True
        if latest.status == "rejected":
            elapsed = self._parse_time(self.clock()) - self._parse_time(latest.created_at)
            return elapsed.total_seconds() >= self.settings.motivation_review_interval_seconds
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT source_state_hash FROM motivation_reviews WHERE review_id = ?",
                (latest.review_id,),
            ).fetchone()
        if row is None or row["source_state_hash"] != source_state_hash:
            return True
        elapsed = self._parse_time(self.clock()) - self._parse_time(latest.created_at)
        return bool(elapsed.total_seconds() >= self.settings.motivation_review_interval_seconds)

    def _successful_proposal(
        self, purpose: str, context: _MotivationContext
    ) -> tuple[MotivationDevelopmentProposal, str] | None:
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT call_id, response_json FROM model_calls WHERE subject_id = ? "
                "AND purpose = ? AND status = 'succeeded' ORDER BY created_at DESC",
                (self.subject_id, purpose),
            ).fetchall()
        for row in rows:
            response = json.loads(decompress_text(row["response_json"]) or "null")
            content = response.get("content") if isinstance(response, dict) else None
            if not isinstance(content, str):
                raise IntegrityError("successful motivation call has no content")
            proposal = MotivationDevelopmentProposal.model_validate_json(content)
            # Recover the provider fact even when local validation rejects it.
            # The caller records that rejection atomically instead of losing
            # the result or reissuing a paid call at the daily boundary.
            return proposal, str(row["call_id"])
        return None

    def _existing(self, idempotency_key: str) -> MotivationReviewRecord | None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM motivation_reviews WHERE subject_id = ? AND idempotency_key = ?",
                (self.subject_id, idempotency_key),
            ).fetchone()
        return None if row is None else self._review_from_row(row)

    def _terminal_call_exists(self, idempotency_key: str) -> bool:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT status FROM model_calls WHERE subject_id = ? AND idempotency_key = ?",
                (self.subject_id, idempotency_key),
            ).fetchone()
        return row is not None and row["status"] in {"succeeded", "failed", "unknown"}

    def _calls_today(self) -> int:
        with self.database.connection() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM model_calls WHERE subject_id = ? "
                    "AND purpose LIKE 'motivation_development:%' "
                    "AND substr(created_at, 1, 10) = ?",
                    (self.subject_id, self.clock()[:10]),
                ).fetchone()[0]
            )

    def _review_count(self) -> int:
        with self.database.connection() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM motivation_reviews WHERE subject_id = ?",
                    (self.subject_id,),
                ).fetchone()[0]
            )

    def _load_values(self, connection: Any) -> dict[str, ValueProfileRecord]:
        rows = connection.execute(
            "SELECT * FROM value_profiles WHERE subject_id = ?", (self.subject_id,)
        ).fetchall()
        return {str(row["value_id"]): self._value_from_row(row) for row in rows}

    def _load_missions(self, connection: Any) -> dict[str, MissionCandidateRecord]:
        rows = connection.execute(
            "SELECT * FROM mission_candidates WHERE subject_id = ?", (self.subject_id,)
        ).fetchall()
        return {str(row["mission_id"]): self._mission_from_row(row) for row in rows}

    def _resolve_value_reference(self, connection: Any, value_reference: str) -> str:
        row = connection.execute(
            "SELECT value_id FROM value_profiles WHERE subject_id = ? "
            "AND (value_id = ? OR value_key = ?)",
            (self.subject_id, value_reference, value_reference),
        ).fetchone()
        if row is None:
            raise IntegrityError("mission value reference is missing at commit")
        return str(row["value_id"])

    @classmethod
    def _load_value(cls, connection: Any, value_id: str) -> ValueProfileRecord:
        row = connection.execute(
            "SELECT * FROM value_profiles WHERE value_id = ?", (value_id,)
        ).fetchone()
        if row is None:
            raise IntegrityError("value profile is missing")
        return cls._value_from_row(row)

    @classmethod
    def _load_mission(cls, connection: Any, mission_id: str) -> MissionCandidateRecord:
        row = connection.execute(
            "SELECT * FROM mission_candidates WHERE mission_id = ?", (mission_id,)
        ).fetchone()
        if row is None:
            raise IntegrityError("mission candidate is missing")
        return cls._mission_from_row(row)

    @classmethod
    def _value_from_row(cls, row: Any) -> ValueProfileRecord:
        value_id = row["value_id"]
        with durable_boundary("value profile", value_id):
            sources = (
                durable_string_list(row["source_event_ids_json"], "value event sources", value_id),
                durable_string_list(
                    row["source_memory_ids_json"], "value memory sources", value_id
                ),
                durable_string_list(
                    row["source_belief_ids_json"], "value belief sources", value_id
                ),
                durable_string_list(row["source_goal_ids_json"], "value goal sources", value_id),
                durable_string_list(
                    row["source_relationship_ids_json"], "value relationship sources", value_id
                ),
            )
            weight = durable_float(row["weight"], "value profile", value_id)
            confidence = durable_float(row["confidence"], "value profile", value_id)
            current_revision = durable_int(row["current_revision"], "value profile", value_id)
            expected = cls._value_hash(
                row["value_key"],
                row["title"],
                row["description"],
                weight,
                confidence,
                row["status"],
                *sources,
                current_revision,
            )
            if expected != row["state_hash"]:
                raise IntegrityError(f"value profile mismatch: {value_id}")
            return ValueProfileRecord(
                value_id,
                row["subject_id"],
                row["value_key"],
                row["title"],
                row["description"],
                weight,
                confidence,
                row["status"],
                current_revision,
                row["created_at"],
                row["updated_at"],
            )

    @classmethod
    def _mission_from_row(cls, row: Any) -> MissionCandidateRecord:
        mission_id = row["mission_id"]
        with durable_boundary("mission candidate", mission_id):
            sources = (
                durable_string_list(
                    row["source_value_ids_json"], "mission value sources", mission_id
                ),
                durable_string_list(
                    row["source_event_ids_json"], "mission event sources", mission_id
                ),
                durable_string_list(
                    row["source_memory_ids_json"], "mission memory sources", mission_id
                ),
                durable_string_list(
                    row["source_belief_ids_json"], "mission belief sources", mission_id
                ),
                durable_string_list(
                    row["source_goal_ids_json"], "mission goal sources", mission_id
                ),
            )
            commitment = durable_float(row["commitment"], "mission candidate", mission_id)
            confidence = durable_float(row["confidence"], "mission candidate", mission_id)
            current_revision = durable_int(row["current_revision"], "mission candidate", mission_id)
            expected = cls._mission_hash(
                row["title"],
                row["statement"],
                row["horizon"],
                commitment,
                confidence,
                row["status"],
                *sources,
                current_revision,
            )
            if expected != row["state_hash"]:
                raise IntegrityError(f"mission candidate mismatch: {mission_id}")
            return MissionCandidateRecord(
                mission_id,
                row["subject_id"],
                row["title"],
                row["statement"],
                row["horizon"],
                commitment,
                confidence,
                row["status"],
                current_revision,
                row["created_at"],
                row["updated_at"],
            )

    @classmethod
    def _review_from_row(cls, row: Any) -> MotivationReviewRecord:
        review_id = row["review_id"]
        with durable_boundary("motivation review", review_id):
            proposal = durable_json(row["proposal_json"], "motivation proposal", review_id)
            if not isinstance(proposal, dict) or content_hash(proposal) != row["proposal_hash"]:
                raise IntegrityError(f"motivation proposal mismatch: {review_id}")
            value_ids = durable_string_list(
                row["changed_value_ids_json"], "motivation changed values", review_id
            )
            mission_ids = durable_string_list(
                row["changed_mission_ids_json"], "motivation changed missions", review_id
            )
            expected = cls._review_hash(
                row["model_call_id"],
                row["status"],
                row["summary"],
                row["source_state_hash"],
                row["proposal_hash"],
                value_ids,
                mission_ids,
                row["created_at"],
            )
            if expected != row["state_hash"]:
                raise IntegrityError(f"motivation review mismatch: {review_id}")
            return MotivationReviewRecord(
                review_id,
                row["subject_id"],
                row["model_call_id"],
                row["status"],
                row["summary"],
                value_ids,
                mission_ids,
                row["created_at"],
            )

    @staticmethod
    def _value_key(title: str) -> str:
        normalized = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
        return normalized or content_hash(title)[:24]

    @staticmethod
    def _value_sources(
        item: ValueDevelopmentProposal,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        return (
            item.source_event_ids,
            item.source_memory_ids,
            item.source_belief_ids,
            item.source_goal_ids,
            item.source_relationship_ids,
        )

    @staticmethod
    def _mission_sources(
        item: MissionDevelopmentProposal,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        return (
            item.source_value_ids,
            item.source_event_ids,
            item.source_memory_ids,
            item.source_belief_ids,
            item.source_goal_ids,
        )

    @staticmethod
    def _value_hash(
        value_key: str,
        title: str,
        description: str,
        weight: float,
        confidence: float,
        status: str,
        event_ids: tuple[str, ...],
        memory_ids: tuple[str, ...],
        belief_ids: tuple[str, ...],
        goal_ids: tuple[str, ...],
        relationship_ids: tuple[str, ...],
        revision: int,
    ) -> str:
        return content_hash(
            {
                "value_key": value_key,
                "title": title,
                "description": description,
                "weight": weight,
                "confidence": confidence,
                "status": status,
                "source_event_ids": list(event_ids),
                "source_memory_ids": list(memory_ids),
                "source_belief_ids": list(belief_ids),
                "source_goal_ids": list(goal_ids),
                "source_relationship_ids": list(relationship_ids),
                "current_revision": revision,
            }
        )

    @staticmethod
    def _value_revision_hash(
        title: str,
        description: str,
        weight: float,
        confidence: float,
        status: str,
        event_ids: tuple[str, ...],
        memory_ids: tuple[str, ...],
        belief_ids: tuple[str, ...],
        goal_ids: tuple[str, ...],
        relationship_ids: tuple[str, ...],
        reason: str,
    ) -> str:
        return content_hash(
            {
                "title": title,
                "description": description,
                "weight": weight,
                "confidence": confidence,
                "status": status,
                "source_event_ids": list(event_ids),
                "source_memory_ids": list(memory_ids),
                "source_belief_ids": list(belief_ids),
                "source_goal_ids": list(goal_ids),
                "source_relationship_ids": list(relationship_ids),
                "reason": reason,
            }
        )

    @staticmethod
    def _mission_hash(
        title: str,
        statement: str,
        horizon: str,
        commitment: float,
        confidence: float,
        status: str,
        value_ids: tuple[str, ...],
        event_ids: tuple[str, ...],
        memory_ids: tuple[str, ...],
        belief_ids: tuple[str, ...],
        goal_ids: tuple[str, ...],
        revision: int,
    ) -> str:
        return content_hash(
            {
                "title": title,
                "statement": statement,
                "horizon": horizon,
                "commitment": commitment,
                "confidence": confidence,
                "status": status,
                "source_value_ids": list(value_ids),
                "source_event_ids": list(event_ids),
                "source_memory_ids": list(memory_ids),
                "source_belief_ids": list(belief_ids),
                "source_goal_ids": list(goal_ids),
                "current_revision": revision,
            }
        )

    @staticmethod
    def _mission_revision_hash(
        title: str,
        statement: str,
        horizon: str,
        commitment: float,
        confidence: float,
        status: str,
        value_ids: tuple[str, ...],
        event_ids: tuple[str, ...],
        memory_ids: tuple[str, ...],
        belief_ids: tuple[str, ...],
        goal_ids: tuple[str, ...],
        reason: str,
    ) -> str:
        return content_hash(
            {
                "title": title,
                "statement": statement,
                "horizon": horizon,
                "commitment": commitment,
                "confidence": confidence,
                "status": status,
                "source_value_ids": list(value_ids),
                "source_event_ids": list(event_ids),
                "source_memory_ids": list(memory_ids),
                "source_belief_ids": list(belief_ids),
                "source_goal_ids": list(goal_ids),
                "reason": reason,
            }
        )

    @staticmethod
    def _review_hash(
        call_id: str,
        status: str,
        summary: str,
        source_state_hash: str,
        proposal_hash: str,
        value_ids: tuple[str, ...],
        mission_ids: tuple[str, ...],
        created_at: str,
    ) -> str:
        return content_hash(
            {
                "model_call_id": call_id,
                "status": status,
                "summary": summary,
                "source_state_hash": source_state_hash,
                "proposal_hash": proposal_hash,
                "changed_value_ids": list(value_ids),
                "changed_mission_ids": list(mission_ids),
                "created_at": created_at,
            }
        )

    @staticmethod
    def _parse_time(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("motivation time requires a timezone")
        return parsed.astimezone(UTC)
