from __future__ import annotations

import base64
import binascii
import json
import re
from datetime import UTC, datetime
from typing import Any, ClassVar

from noyra.core.database import Database
from noyra.core.errors import NotFoundError
from noyra.core.redaction import redact_secrets
from noyra.core.types import canonical_json, strict_json_loads

from .diary import PublicDiaryStore
from .posts import PublicPostStore
from .store import InteractionStore


class PublicProjection:
    """Read-only views with an explicit anonymous/private state boundary.

    ``state`` is the anonymous ``PublicSubjectStateV1`` contract.  The former
    detailed state remains available through ``private_state`` for an
    authenticated read route; keeping the two methods separate prevents a
    caller from accidentally widening the public projection when adding a
    private field.
    """

    PUBLIC_STATE_SCHEMA = "PublicSubjectStateV1"
    PUBLIC_STATE_VERSION = 1
    PUBLIC_STATE_FIELDS = frozenset(
        {
            "schema",
            "schema_version",
            "subject_id",
            "display_name",
            "lifecycle",
            "online",
            "public_diary_count",
        }
    )
    PUBLIC_LIFECYCLE_FIELDS = frozenset({"state"})
    PUBLIC_ONLINE_LIFECYCLE_STATES = frozenset(
        {
            "booting",
            "orienting",
            "active",
            "paused",
            "winding_down",
            "reflective_sleep",
            "deep_sleep",
            "waking",
            "resetting",
        }
    )
    RUNTIME_LOG_CURSOR_VERSION = "runtime-log-cursor/v1"
    RUNTIME_LOG_SOURCES: ClassVar[tuple[tuple[str, str, str, str, str, str, str], ...]] = (
        (
            "event",
            "events",
            "occurred_at",
            "event_id",
            "processing_status",
            "event_type || ' / ' || source",
            "idx_runtime_logs_events_keyset",
        ),
        (
            "model_call",
            "model_calls",
            "created_at",
            "call_id",
            "status",
            "purpose || ' / ' || provider || ':' || model",
            "idx_runtime_logs_model_calls_keyset",
        ),
        (
            "action",
            "actions",
            "prepared_at",
            "action_id",
            "status",
            "action_type || ' / ' || tool",
            "idx_runtime_logs_actions_keyset",
        ),
        (
            "epistemic_review",
            "epistemic_review_runs",
            "created_at",
            "review_id",
            "status",
            "summary",
            "idx_runtime_logs_epistemic_keyset",
        ),
        (
            "relationship_social",
            "relationship_social_runs",
            "created_at",
            "social_id",
            "disposition",
            "topic || ' / ' || channel",
            "idx_runtime_logs_relationship_keyset",
        ),
        (
            "self_model",
            "self_models",
            "created_at",
            "self_model_id",
            "status",
            "'operational self-model version ' || version",
            "idx_runtime_logs_self_models_keyset",
        ),
        (
            "intrinsic_thought",
            "thought_episodes",
            "created_at",
            "thought_id",
            "disposition",
            "summary",
            "idx_runtime_logs_thoughts_keyset",
        ),
        (
            "metacognition",
            "metacognitive_decisions",
            "created_at",
            "decision_id",
            "strategy",
            "reason_code",
            "idx_runtime_logs_metacognition_keyset",
        ),
        (
            "motivation",
            "motivation_reviews",
            "created_at",
            "review_id",
            "status",
            "summary",
            "idx_runtime_logs_motivation_keyset",
        ),
        (
            "consciousness",
            "consciousness_frames",
            "created_at",
            "frame_id",
            "consciousness_state",
            "workflow || ' / ' || reason_code",
            "idx_runtime_logs_consciousness_keyset",
        ),
        (
            "routing",
            "cognitive_route_decisions",
            "created_at",
            "decision_id",
            "selected_route",
            "purpose || ' / ' || reason_code",
            "idx_runtime_logs_routing_keyset",
        ),
        (
            "autonomous_project",
            "autonomous_project_reviews",
            "created_at",
            "review_id",
            "disposition",
            "summary",
            "idx_runtime_logs_projects_keyset",
        ),
        (
            "audit",
            "audit_records",
            "occurred_at",
            "audit_id",
            "action",
            "actor",
            "idx_runtime_logs_audit_keyset",
        ),
    )

    def __init__(self, database: Database):
        self.database = database
        self.diary_store = PublicDiaryStore(database)
        self.interactions = InteractionStore(database)

    def state(self, subject_id: str) -> dict[str, Any]:
        """Return only fields approved for unauthenticated state reads.

        This method deliberately queries no goal, mission, project,
        metacognition, consciousness, fatigue, memory, relationship, or model
        tables.  The absence of those reads is part of the privacy boundary,
        rather than a response-time or frontend convention.
        """
        with self.database.connection() as connection:
            identity = connection.execute(
                """SELECT subject_id, project_name, personal_name FROM subject_identity
                   WHERE subject_id = ?""",
                (subject_id,),
            ).fetchone()
            lifecycle = connection.execute(
                "SELECT state FROM runtime_state WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            diary_count = connection.execute(
                "SELECT COUNT(*) FROM public_diary_entries WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()[0]
        if identity is None or lifecycle is None:
            raise NotFoundError(f"public subject state not found: {subject_id}")
        lifecycle_state = str(lifecycle["state"])
        state = {
            "schema": self.PUBLIC_STATE_SCHEMA,
            "schema_version": self.PUBLIC_STATE_VERSION,
            "subject_id": identity["subject_id"],
            "display_name": identity["personal_name"] or identity["project_name"],
            "lifecycle": {"state": lifecycle_state},
            "online": lifecycle_state in self.PUBLIC_ONLINE_LIFECYCLE_STATES,
            "public_diary_count": int(diary_count),
        }
        if (
            set(state) != self.PUBLIC_STATE_FIELDS
            or set(state["lifecycle"]) != self.PUBLIC_LIFECYCLE_FIELDS
        ):
            raise RuntimeError("PublicSubjectStateV1 serializer widened unexpectedly")
        return state

    def private_state(self, subject_id: str) -> dict[str, Any]:
        """Return the detailed state for an authenticated read-only route."""
        with self.database.connection() as connection:
            identity = connection.execute(
                """SELECT subject_id, project_name, personal_name, identity_status,
                          state_version, last_checkpoint FROM subject_identity
                   WHERE subject_id = ?""",
                (subject_id,),
            ).fetchone()
            lifecycle = connection.execute(
                "SELECT state, reason, version, changed_at FROM runtime_state WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            fatigue = connection.execute(
                "SELECT fatigue, mode, updated_at FROM fatigue_states WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            diary_count = connection.execute(
                "SELECT COUNT(*) FROM public_diary_entries WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()[0]
            goal_counts = connection.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active,
                          SUM(CASE WHEN status = 'candidate' THEN 1 ELSE 0 END) AS candidate
                   FROM goals WHERE subject_id = ?
                   AND status NOT IN ('achieved', 'abandoned')""",
                (subject_id,),
            ).fetchone()
            focus = connection.execute(
                """SELECT g.goal_id, g.title, g.status, r.created_at
                   FROM (
                       SELECT * FROM goal_governance_runs WHERE subject_id = ?
                       ORDER BY created_at DESC, governance_id DESC LIMIT 1
                   ) r
                   LEFT JOIN goals g ON g.goal_id = r.focus_goal_id""",
                (subject_id,),
            ).fetchone()
            evaluation_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN outcome = 'progress' THEN 1 ELSE 0 END) AS progress, "
                "SUM(CASE WHEN outcome = 'failure' THEN 1 ELSE 0 END) AS failures "
                "FROM outcome_evaluations WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            epistemic_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'committed' THEN 1 ELSE 0 END) AS committed "
                "FROM epistemic_review_runs WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            memory_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active, "
                "SUM(CASE WHEN status = 'archived' THEN 1 ELSE 0 END) AS archived "
                "FROM memories WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            recall_count = connection.execute(
                "SELECT COALESCE(SUM(access_count), 0) FROM memory_accesses WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()[0]
            identity_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN origin='legacy_observed' THEN 1 ELSE 0 END) AS legacy, "
                "SUM(CASE WHEN review_reasons_json<>'[]' THEN 1 ELSE 0 END) AS review "
                "FROM relationship_identity_bindings WHERE subject_id=?",
                (subject_id,),
            ).fetchone()
            social_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN disposition = 'contact' THEN 1 ELSE 0 END) AS contacts, "
                "SUM(CASE WHEN disposition = 'request_help' THEN 1 ELSE 0 END) AS help_requests, "
                "SUM(CASE WHEN disposition IN ('wait', 'respect_distance') "
                "THEN 1 ELSE 0 END) AS non_contacts "
                "FROM relationship_social_runs WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            relationship_count = connection.execute(
                "SELECT COUNT(*) FROM relationships WHERE subject_id = ? AND entity_type = 'human'",
                (subject_id,),
            ).fetchone()[0]
            self_model = connection.execute(
                "SELECT version, status, created_at FROM self_models WHERE subject_id = ? "
                "ORDER BY version DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
            thought_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN changed_state = 1 THEN 1 ELSE 0 END) AS changed, "
                "SUM(CASE WHEN created_goal_id IS NOT NULL THEN 1 ELSE 0 END) AS goals "
                "FROM thought_episodes WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            open_thought_count = connection.execute(
                "SELECT COUNT(*) FROM thought_agenda_items WHERE subject_id = ? "
                "AND status IN ('open', 'cooling')",
                (subject_id,),
            ).fetchone()[0]
            metacognitive_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN strategy = 'wait' THEN 1 ELSE 0 END) AS waits, "
                "SUM(CASE WHEN strategy = 'sleep' THEN 1 ELSE 0 END) AS sleeps "
                "FROM metacognitive_decisions WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            latest_metacognition = connection.execute(
                "SELECT strategy, reason_code, score, created_at FROM metacognitive_decisions "
                "WHERE subject_id = ? ORDER BY created_at DESC, decision_id DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
            value_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'established' THEN 1 ELSE 0 END) AS established "
                "FROM value_profiles WHERE subject_id = ? AND status != 'retired'",
                (subject_id,),
            ).fetchone()
            current_mission = connection.execute(
                "SELECT title, horizon, commitment, confidence, status, updated_at "
                "FROM mission_candidates WHERE subject_id = ? AND status != 'retired' "
                "ORDER BY CASE status WHEN 'adopted' THEN 0 WHEN 'provisional' THEN 1 "
                "WHEN 'candidate' THEN 2 ELSE 3 END, commitment DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
            latest_frame = connection.execute(
                "SELECT sequence_number, consciousness_state, attention_type, workflow, "
                "reason_code, resource_pool, next_wake_at, created_at "
                "FROM consciousness_frames WHERE subject_id = ? "
                "ORDER BY sequence_number DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
            cognitive_pool_counts = connection.execute(
                "SELECT resource_pool, COUNT(*) AS calls, "
                "COALESCE(SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END), 0) AS succeeded "
                "FROM model_calls WHERE subject_id = ? GROUP BY resource_pool",
                (subject_id,),
            ).fetchall()
            project_counts = connection.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active, "
                "SUM(CASE WHEN status IN ('paused','blocked') THEN 1 ELSE 0 END) AS waiting, "
                "SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed "
                "FROM autonomous_projects WHERE subject_id = ?",
                (subject_id,),
            ).fetchone()
            current_project = connection.execute(
                "SELECT project_id, project_type, title, deliverable, status, progress, "
                "updated_at FROM autonomous_projects WHERE subject_id = ? "
                "AND status IN ('planned','active','paused','blocked') "
                "ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'planned' THEN 1 "
                "WHEN 'blocked' THEN 2 ELSE 3 END, updated_at DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
        if identity is None or lifecycle is None:
            raise NotFoundError(f"public subject state not found: {subject_id}")
        return {
            "subject_id": identity["subject_id"],
            "project_name": identity["project_name"],
            "personal_name": identity["personal_name"],
            "identity_status": identity["identity_status"],
            "state_version": int(identity["state_version"]),
            "last_checkpoint": identity["last_checkpoint"],
            "lifecycle": {
                "state": lifecycle["state"],
                "reason": lifecycle["reason"],
                "version": int(lifecycle["version"]),
                "changed_at": lifecycle["changed_at"],
            },
            "fatigue": None
            if fatigue is None
            else {
                "score": float(fatigue["fatigue"]),
                "mode": fatigue["mode"],
                "updated_at": fatigue["updated_at"],
            },
            "public_diary_count": int(diary_count),
            "goal_summary": {
                "non_terminal_count": int(goal_counts["total"]),
                "active_count": int(goal_counts["active"] or 0),
                "candidate_count": int(goal_counts["candidate"] or 0),
                "focus": None
                if focus is None or focus["status"] != "active"
                else {
                    "goal_id": focus["goal_id"],
                    "title": focus["title"],
                    "chosen_at": focus["created_at"],
                },
            },
            "learning_summary": {
                "evaluation_count": int(evaluation_counts["total"]),
                "verified_progress_count": int(evaluation_counts["progress"] or 0),
                "failure_count": int(evaluation_counts["failures"] or 0),
                "epistemic_review_count": int(epistemic_counts["total"]),
                "epistemic_change_count": int(epistemic_counts["committed"] or 0),
                "memory_count": int(memory_counts["total"]),
                "active_memory_count": int(memory_counts["active"] or 0),
                "archived_memory_count": int(memory_counts["archived"] or 0),
                "memory_recall_count": int(recall_count),
            },
            "relationship_summary": {
                "known_human_count": int(relationship_count),
                "identity_binding_count": int(identity_counts["total"]),
                "legacy_observed_count": int(identity_counts["legacy"] or 0),
                "identity_review_required_count": int(identity_counts["review"] or 0),
                "identity_evidence_note": (
                    "旧关系保留升级时的身份绑定。这不代表更早的归属已被证明。"
                    "需要复核的关系不会用于自动外联。"
                ),
                "social_review_count": int(social_counts["total"]),
                "contact_count": int(social_counts["contacts"] or 0),
                "help_request_count": int(social_counts["help_requests"] or 0),
                "non_contact_count": int(social_counts["non_contacts"] or 0),
            },
            "self_model_summary": None
            if self_model is None
            else {
                "version": int(self_model["version"]),
                "status": self_model["status"],
                "updated_at": self_model["created_at"],
            },
            "thought_summary": {
                "open_agenda_count": int(open_thought_count),
                "episode_count": int(thought_counts["total"]),
                "changed_episode_count": int(thought_counts["changed"] or 0),
                "created_goal_count": int(thought_counts["goals"] or 0),
            },
            "metacognition_summary": {
                "decision_count": int(metacognitive_counts["total"]),
                "wait_count": int(metacognitive_counts["waits"] or 0),
                "sleep_choice_count": int(metacognitive_counts["sleeps"] or 0),
                "latest": None
                if latest_metacognition is None
                else {
                    "strategy": latest_metacognition["strategy"],
                    "reason_code": latest_metacognition["reason_code"],
                    "score": float(latest_metacognition["score"]),
                    "chosen_at": latest_metacognition["created_at"],
                },
            },
            "motivation_summary": {
                "value_count": int(value_counts["total"]),
                "established_value_count": int(value_counts["established"] or 0),
                "mission": None
                if current_mission is None
                else {
                    "title": current_mission["title"],
                    "horizon": current_mission["horizon"],
                    "commitment": float(current_mission["commitment"]),
                    "confidence": float(current_mission["confidence"]),
                    "status": current_mission["status"],
                    "updated_at": current_mission["updated_at"],
                },
            },
            "consciousness": None
            if latest_frame is None
            else {
                "sequence_number": int(latest_frame["sequence_number"]),
                "state": latest_frame["consciousness_state"],
                "attention_type": latest_frame["attention_type"],
                "workflow": latest_frame["workflow"],
                "reason_code": latest_frame["reason_code"],
                "resource_pool": latest_frame["resource_pool"],
                "next_wake_at": latest_frame["next_wake_at"],
                "created_at": latest_frame["created_at"],
            },
            "model_usage": {
                str(row["resource_pool"]): {
                    "calls": int(row["calls"]),
                    "succeeded": int(row["succeeded"]),
                }
                for row in cognitive_pool_counts
            },
            "project_summary": {
                "project_count": int(project_counts["total"]),
                "active_count": int(project_counts["active"] or 0),
                "waiting_count": int(project_counts["waiting"] or 0),
                "completed_count": int(project_counts["completed"] or 0),
                "current": None
                if current_project is None
                else {
                    "project_id": current_project["project_id"],
                    "project_type": current_project["project_type"],
                    "title": current_project["title"],
                    "deliverable": current_project["deliverable"],
                    "status": current_project["status"],
                    "progress": float(current_project["progress"]),
                    "updated_at": current_project["updated_at"],
                },
            },
        }

    def runtime_logs(
        self,
        subject_id: str,
        *,
        limit: int = 100,
        cursor: str | None = None,
        category: str | None = None,
        status: str | None = None,
        since: str | None = None,
        until: str | None = None,
        summary_only: bool = False,
    ) -> dict[str, Any]:
        bounded = max(1, min(limit, 1_000))
        if category is not None and category not in {s[0] for s in _RUNTIME_LOG_SOURCE_CATALOG}:
            raise ValueError("invalid runtime log category")
        if status is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", status):
            raise ValueError("invalid runtime log status")
        since = self._log_timestamp(since)
        until = self._log_timestamp(until)
        if since and until and since >= until:
            raise ValueError("invalid runtime log interval")
        cursor_key: tuple[str, str, str] | None = None
        with self.database.read_transaction() as connection:
            if cursor is None:
                anchors = {
                    category: int(
                        connection.execute(
                            f'SELECT COALESCE(MAX(rowid), 0) FROM "{table}"'
                        ).fetchone()[0]
                    )
                    for category, table, *_ in _RUNTIME_LOG_SOURCE_CATALOG
                }
            else:
                cursor_key, anchors = self._decode_runtime_log_cursor(cursor)
            merged: list[dict[str, Any]] = []
            for source in _RUNTIME_LOG_SOURCE_CATALOG:
                source_category = source[0]
                if category is not None and source_category != category:
                    continue
                query, parameters = self._runtime_log_query(
                    source,
                    subject_id,
                    anchors[source_category],
                    bounded + 1,
                    cursor_key,
                    status=status,
                    since=since,
                    until=until,
                )
                merged.extend(dict(row) for row in connection.execute(query, parameters))
        merged.sort(
            key=lambda item: (
                str(item["occurred_at"]),
                str(item["category"]),
                str(item["record_id"]),
            ),
            reverse=True,
        )
        page = merged[:bounded]
        next_cursor = None
        if len(merged) > bounded and page:
            last = page[-1]
            next_cursor = self._encode_runtime_log_cursor(
                str(last["occurred_at"]),
                str(last["category"]),
                str(last["record_id"]),
                anchors,
            )
        safe_page = redact_secrets(page)
        if not isinstance(safe_page, list):
            raise TypeError("sanitized runtime log page is not a list")
        if summary_only:
            for item in safe_page:
                if item["category"] in {
                    "epistemic_review",
                    "relationship_social",
                    "intrinsic_thought",
                    "motivation",
                    "autonomous_project",
                }:
                    item["summary"] = item["category"]
        return {
            "items": safe_page,
            "next_cursor": next_cursor,
            "page": {
                "scope": "anchored_keyset_page",
                "returned": len(safe_page),
                "record_limit": bounded,
                "has_more": next_cursor is not None,
            },
        }

    @staticmethod
    def _log_timestamp(value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError("invalid timestamp")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timestamp needs timezone")
        return parsed.astimezone(UTC).isoformat(timespec="milliseconds")

    def lifecycle_summary(self, subject_id: str) -> dict[str, Any]:
        """Operator summary without free-text reasons or reflection content."""
        with self.database.read_transaction() as connection:
            state = connection.execute(
                "SELECT state, changed_at FROM runtime_state WHERE subject_id=?",
                (subject_id,),
            ).fetchone()
            sleep = connection.execute(
                "SELECT status, trigger_type, trigger_reason, started_at, wake_after, completed_at "
                "FROM sleep_runs WHERE subject_id=? ORDER BY started_at DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
            rows = connection.execute(
                "SELECT t.from_status, t.to_status, t.created_at FROM sleep_transitions t "
                "JOIN sleep_runs s ON s.sleep_id=t.sleep_id WHERE s.subject_id=? "
                "ORDER BY t.created_at DESC, t.transition_id DESC LIMIT 30",
                (subject_id,),
            ).fetchall()
            lifecycle_rows = connection.execute(
                "WITH recent AS (SELECT occurred_at, event_id, event_type, payload_json "
                "FROM events WHERE subject_id=? "
                "ORDER BY occurred_at DESC, event_id DESC LIMIT 5000) "
                "SELECT occurred_at, json_extract(payload_json, '$.from') AS from_state, "
                "json_extract(payload_json, '$.to') AS to_state FROM recent "
                "WHERE event_type IN ('lifecycle_transition', 'lifecycle_recovery') "
                "ORDER BY occurred_at DESC, event_id DESC LIMIT 30",
                (subject_id,),
            ).fetchall()
        if state is None:
            raise NotFoundError("subject lifecycle not found")
        sleep_summary = None
        if sleep is not None:
            sleep_summary = dict(sleep)
            reason = str(sleep_summary.pop("trigger_reason"))
            allowed_reasons = {
                "fatigue_threshold",
                "hard_resource_budget_exhausted",
                "repeated_failure_pressure",
                "goal_conflict_pressure",
                "information_staleness",
            }
            sleep_summary["reason_codes"] = [
                code for code in reason.split(",") if code in allowed_reasons
            ]
        sampled_at = datetime.now(UTC)
        last_active_seconds = None
        active_end = None
        for transition in lifecycle_rows:
            if transition["from_state"] == "active" and active_end is None:
                active_end = datetime.fromisoformat(transition["occurred_at"])
            if transition["to_state"] == "active" and active_end is not None:
                active_start = datetime.fromisoformat(transition["occurred_at"])
                last_active_seconds = max(0, int((active_end - active_start).total_seconds()))
                break
        return {
            "lifecycle": dict(state),
            "state_elapsed_seconds": max(
                0, int((sampled_at - datetime.fromisoformat(state["changed_at"])).total_seconds())
            ),
            "last_active_seconds": last_active_seconds,
            "sleep": sleep_summary,
            "transitions": [dict(row) for row in rows],
            "sampled_at": sampled_at.isoformat(),
        }

    @classmethod
    def _runtime_log_query(
        cls,
        source: tuple[str, str, str, str, str, str, str],
        subject_id: str,
        anchor: int,
        limit: int,
        cursor_key: tuple[str, str, str] | None,
        *,
        status: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> tuple[str, tuple[Any, ...]]:
        if not isinstance(source, tuple) or source not in _RUNTIME_LOG_SOURCE_CATALOG:
            raise ValueError("invalid runtime log source selector")
        category, table, time_column, id_column, status_expression, summary, index = source
        predicate = ""
        parameters: list[Any] = [category, subject_id, anchor]
        if cursor_key is not None:
            cursor_time, cursor_category, cursor_id = cursor_key
            if category < cursor_category:
                predicate = f' AND "{time_column}" <= ?'
                parameters.append(cursor_time)
            elif category == cursor_category:
                predicate = (
                    f' AND ("{time_column}" < ? OR ("{time_column}" = ? AND "{id_column}" < ?))'
                )
                parameters.extend((cursor_time, cursor_time, cursor_id))
            else:
                predicate = f' AND "{time_column}" < ?'
                parameters.append(cursor_time)
        for value, clause in (
            (status, f" AND ({status_expression}) = ?"),
            (since, f' AND "{time_column}" >= ?'),
            (until, f' AND "{time_column}" < ?'),
        ):
            if value is not None:
                predicate += clause
                parameters.append(value)
        parameters.append(limit)
        query = (
            f'SELECT "{time_column}" AS occurred_at, ? AS category, '
            f'"{id_column}" AS record_id, {status_expression} AS status, {summary} AS summary '
            f'FROM "{table}" INDEXED BY "{index}" WHERE subject_id = ? AND rowid <= ?'
            f'{predicate} ORDER BY "{time_column}" DESC, "{id_column}" DESC LIMIT ?'
        )
        return query, tuple(parameters)

    @classmethod
    def _encode_runtime_log_cursor(
        cls,
        occurred_at: str,
        category: str,
        record_id: str,
        anchors: dict[str, int],
    ) -> str:
        payload = {
            "version": cls.RUNTIME_LOG_CURSOR_VERSION,
            "occurred_at": occurred_at,
            "category": category,
            "record_id": record_id,
            "anchors": anchors,
        }
        return (
            base64.urlsafe_b64encode(canonical_json(payload).encode("utf-8"))
            .rstrip(b"=")
            .decode("ascii")
        )

    @classmethod
    def _decode_runtime_log_cursor(cls, cursor: str) -> tuple[tuple[str, str, str], dict[str, int]]:
        if not cursor or len(cursor) > 8_192:
            raise ValueError("runtime log cursor is invalid")
        try:
            padding = "=" * (-len(cursor) % 4)
            payload = strict_json_loads(base64.urlsafe_b64decode(cursor + padding))
        except (binascii.Error, UnicodeError, ValueError) as error:
            raise ValueError("runtime log cursor is invalid") from error
        categories = {source[0] for source in cls.RUNTIME_LOG_SOURCES}
        if (
            not isinstance(payload, dict)
            or set(payload) != {"version", "occurred_at", "category", "record_id", "anchors"}
            or payload["version"] != cls.RUNTIME_LOG_CURSOR_VERSION
            or not isinstance(payload["occurred_at"], str)
            or not isinstance(payload["category"], str)
            or payload["category"] not in categories
            or not isinstance(payload["record_id"], str)
            or not isinstance(payload["anchors"], dict)
            or set(payload["anchors"]) != categories
            or any(
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
                or value > (1 << 63) - 1
                for value in payload["anchors"].values()
            )
        ):
            raise ValueError("runtime log cursor is invalid")
        anchors = {str(key): int(value) for key, value in payload["anchors"].items()}
        return (
            str(payload["occurred_at"]),
            str(payload["category"]),
            str(payload["record_id"]),
        ), anchors

    def diary(self, subject_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return [entry.__dict__ for entry in self.diary_store.list(subject_id, limit=limit)]

    def behavior_logs(self, subject_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 1_000))
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT l.occurred_at AS original_occurred_at,
                          l.public_goal_reference AS original_public_goal_reference,
                          l.public_target AS original_public_target,
                          l.result_status AS original_result_status,
                          l.side_effect_summary AS original_side_effect_summary,
                          l.resource_summary AS original_resource_summary,
                          l.public_explanation AS original_public_explanation,
                          l.redaction_reason AS original_redaction_reason,
                          l.action_type, l.tool,
                          r.revision_number, r.occurred_at, r.public_goal_reference,
                          r.public_target, r.result_status, r.side_effect_summary,
                          r.resource_summary, r.public_explanation, r.redaction_reason
                   FROM behavior_logs l
                   JOIN behavior_log_revisions r ON r.log_id = l.log_id
                    AND r.revision_number = (
                        SELECT MAX(r2.revision_number)
                        FROM behavior_log_revisions r2 WHERE r2.log_id = l.log_id
                    )
                   WHERE l.subject_id = ?
                   ORDER BY r.occurred_at DESC, l.log_id DESC LIMIT ?""",
                (subject_id, bounded),
            ).fetchall()
        return [dict(row) for row in rows]

    def goals_view(self, subject_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 1_000))
        with self.database.connection() as connection:
            focus = connection.execute(
                "SELECT focus_goal_id FROM goal_governance_runs WHERE subject_id = ? "
                "ORDER BY created_at DESC, governance_id DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
            focus_goal_id = focus["focus_goal_id"] if focus is not None else None
            rows = connection.execute(
                """SELECT goal_id, title, description, origin, status, priority,
                          commitment, progress, created_at, updated_at
                   FROM goals WHERE subject_id = ?
                   ORDER BY CASE status
                       WHEN 'active' THEN 0 WHEN 'candidate' THEN 1
                       WHEN 'reconsidering' THEN 2 WHEN 'paused' THEN 3 ELSE 4 END,
                       priority DESC, updated_at DESC, goal_id DESC LIMIT ?""",
                (subject_id, bounded),
            ).fetchall()
        return [
            {
                **dict(row),
                "is_focus": row["goal_id"] == focus_goal_id and row["status"] == "active",
            }
            for row in rows
        ]

    def outcomes_view(self, subject_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 1_000))
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT e.created_at, e.goal_id, g.title AS goal_title, e.strategy_kind,
                          e.outcome, e.progress_before, e.progress_after,
                          e.confidence_before, e.confidence_after, e.public_summary
                   FROM outcome_evaluations e JOIN goals g ON g.goal_id = e.goal_id
                   WHERE e.subject_id = ? ORDER BY e.created_at DESC, e.evaluation_id DESC
                   LIMIT ?""",
                (subject_id, bounded),
            ).fetchall()
        return [dict(row) for row in rows]

    def cognitive_activity_summary(
        self,
        subject_id: str,
        *,
        window_days: int = 30,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return an evidence-backed, read-only cognitive activity projection."""
        bounded_days = max(1, min(int(window_days), 365))
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        current = current.astimezone(UTC)
        cutoff_iso = datetime.fromtimestamp(
            current.timestamp() - bounded_days * 86400, UTC
        ).isoformat()

        def json_list(value: Any) -> list[Any]:
            try:
                parsed = json.loads(str(value))
            except (TypeError, ValueError):
                return []
            return parsed if isinstance(parsed, list) else []

        with self.database.connection() as connection:
            topics = connection.execute(
                """SELECT topic_id, question, status, maturity, information_gain,
                          source_count, hypothesis_count, created_at, updated_at
                   FROM research_topics WHERE subject_id=?
                   ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'accepted' THEN 1
                       WHEN 'candidate' THEN 2 WHEN 'paused' THEN 3 ELSE 4 END,
                       updated_at DESC, topic_id LIMIT 20""",
                (subject_id,),
            ).fetchall()
            recent_topics = connection.execute(
                """SELECT topic_id, question, status, maturity, information_gain,
                          source_count, hypothesis_count, updated_at
                   FROM research_topics WHERE subject_id=? AND updated_at>=?
                   ORDER BY updated_at DESC, topic_id LIMIT 20""",
                (subject_id, cutoff_iso),
            ).fetchall()
            searches = connection.execute(
                """SELECT status, final_method, result_count,
                          accepted_source_ids_json, created_at, completed_at
                   FROM research_search_runs
                   WHERE subject_id=? AND created_at>=?
                   ORDER BY created_at DESC""",
                (subject_id, cutoff_iso),
            ).fetchall()
            observations = connection.execute(
                """SELECT s.source_type, o.status, COUNT(*) AS observation_count,
                          COUNT(DISTINCT o.source_id) AS source_count
                   FROM observations o JOIN world_sources s ON s.source_id=o.source_id
                   WHERE o.subject_id=? AND o.fetched_at>=?
                   GROUP BY s.source_type, o.status
                   ORDER BY s.source_type, o.status""",
                (subject_id, cutoff_iso),
            ).fetchall()
            outcomes = connection.execute(
                """SELECT strategy_kind, source_type, outcome,
                          result_count, accepted_source_count, confidence_before,
                          confidence_after, created_at
                   FROM outcome_evaluations
                   WHERE subject_id=? AND created_at>=?
                   ORDER BY created_at DESC""",
                (subject_id, cutoff_iso),
            ).fetchall()
            strategies = connection.execute(
                """SELECT strategy_kind, method, attempts, successes, failures,
                          inconclusive, confidence, last_outcome, updated_at
                   FROM strategy_profiles WHERE subject_id=?
                   ORDER BY updated_at DESC, profile_id LIMIT 100""",
                (subject_id,),
            ).fetchall()
            predictions = connection.execute(
                """SELECT p.prediction_id, p.status, p.outcome, p.brier_score,
                          p.created_at, p.resolved_at,
                          (SELECT COUNT(*) FROM prediction_reviews r
                           WHERE r.prediction_id=p.prediction_id) AS review_count
                   FROM predictions p WHERE p.subject_id=? AND
                       (p.created_at>=? OR p.resolved_at>=?)
                   ORDER BY COALESCE(p.resolved_at,p.created_at) DESC LIMIT 100""",
                (subject_id, cutoff_iso, cutoff_iso),
            ).fetchall()
            reviews = connection.execute(
                """SELECT * FROM motivation_reviews
                   WHERE subject_id=? AND status IN ('committed','no_change') AND created_at>=?
                   ORDER BY created_at DESC, rowid DESC LIMIT 16""",
                (subject_id, cutoff_iso),
            ).fetchall()

        status_counts: dict[str, int] = {}
        method_counts: dict[str, int] = {}
        accepted_sources = 0
        result_rows = 0
        for row in searches:
            status = str(row["status"])
            method = str(row["final_method"])
            status_counts[status] = status_counts.get(status, 0) + 1
            method_counts[method] = method_counts.get(method, 0) + 1
            accepted_sources += len(json_list(row["accepted_source_ids_json"]))
            result_rows += max(0, int(row["result_count"]))

        outcome_counts: dict[str, int] = {}
        verified_results = 0
        confidence_revisions = 0
        for row in outcomes:
            outcome = str(row["outcome"])
            outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
            verified_results += max(0, int(row["accepted_source_count"]))
            if float(row["confidence_before"]) != float(row["confidence_after"]):
                confidence_revisions += 1

        interest_changes: list[dict[str, Any]] = []
        behavior_feedback: list[dict[str, Any]] = []
        from noyra.cognition.motivation import MotivationDevelopment
        from noyra.cognition.research import AutonomousResearch
        from noyra.core.errors import IntegrityError

        with self.database.read_transaction() as connection:
            for review in reviews:
                try:
                    MotivationDevelopment._review_from_row(review)
                    MotivationDevelopment.verify_review_call(connection, subject_id, review)
                    payload = json.loads(str(review["proposal_json"]))
                except (IntegrityError, TypeError, ValueError):
                    continue
                trajectories = (
                    payload.get("interest_trajectories", []) if isinstance(payload, dict) else []
                )
                if not isinstance(trajectories, list):
                    continue
                for trajectory in trajectories[:6]:
                    if not isinstance(trajectory, dict):
                        continue
                    topic_id = trajectory.get("topic_id")
                    disposition = trajectory.get("disposition")
                    if not isinstance(topic_id, str) or not isinstance(disposition, str):
                        continue
                    topic_owned = connection.execute(
                        "SELECT 1 FROM research_topics WHERE subject_id=? AND topic_id=?",
                        (subject_id, topic_id),
                    ).fetchone()
                    if topic_owned is None:
                        continue
                    review_at = str(review["created_at"])
                    interest_changes.append(
                        {
                            "topic_id": topic_id,
                            "disposition": disposition,
                            "confidence": trajectory.get("confidence"),
                            "review_status": str(review["status"]),
                            "reviewed_at": review_at,
                            "review_id": str(review["review_id"]),
                            "review_of_review_id": trajectory.get("review_of_review_id"),
                            "evidence_assessment": trajectory.get(
                                "evidence_assessment", "insufficient_evidence"
                            ),
                            "assessment_reason": str(trajectory.get("assessment_reason", "")),
                        }
                    )
                    goals = connection.execute(
                        """SELECT DISTINCT g.goal_id,
                                  (SELECT COUNT(DISTINCT other.topic_id)
                                   FROM research_topic_links other
                                   WHERE other.subject_id=l.subject_id
                                     AND other.target_id=l.target_id
                                     AND other.link_type='goal'
                                     AND other.relation='candidate_goal') AS linked_topic_count
                           FROM research_topic_links l
                           JOIN goals g ON g.subject_id=l.subject_id AND g.goal_id=l.target_id
                           WHERE l.subject_id=? AND l.topic_id=? AND l.link_type='goal'
                             AND l.relation='candidate_goal'
                             AND g.status IN ('active','paused','reconsidering','completed')
                           ORDER BY g.goal_id LIMIT 12""",
                        (subject_id, topic_id),
                    ).fetchall()
                    if not goals:
                        behavior_feedback.append(
                            {
                                "topic_id": topic_id,
                                "reviewed_at": review_at,
                                "disposition": disposition,
                                "behavior_state": "insufficient_linked_goal_evidence",
                                "research_run_count": 0,
                                "verified_reading_count": 0,
                                "evaluated_run_count": 0,
                            }
                        )
                        continue
                    uniquely_linked_goals = [
                        goal for goal in goals if int(goal["linked_topic_count"]) == 1
                    ]
                    if not uniquely_linked_goals:
                        behavior_feedback.append(
                            {
                                "topic_id": topic_id,
                                "reviewed_at": review_at,
                                "disposition": disposition,
                                "behavior_state": "insufficient_topic_specific_run_evidence",
                                "linked_goal_count": len(goals),
                                "research_run_count": 0,
                                "verified_reading_count": 0,
                                "evaluated_run_count": 0,
                            }
                        )
                        continue
                    goal_ids = [str(goal["goal_id"]) for goal in uniquely_linked_goals]
                    placeholders = ",".join("?" for _ in goal_ids)
                    run_rows = connection.execute(
                        f"""SELECT * FROM research_search_runs WHERE subject_id=?
                            AND goal_id IN ({placeholders}) AND created_at>?
                            ORDER BY created_at, research_id LIMIT 24""",
                        (subject_id, *goal_ids, review_at),
                    ).fetchall()
                    verified_reading_count = 0
                    reading_receipt_run_count = 0
                    verified_run_ids: list[str] = []
                    unverified_run_count = 0
                    for run in run_rows:
                        try:
                            readings = AutonomousResearch.verified_readings(
                                connection, subject_id, run
                            )
                        except (IntegrityError, KeyError, TypeError, ValueError):
                            unverified_run_count += 1
                            continue
                        verified_run_ids.append(str(run["research_id"]))
                        if readings is not None:
                            reading_receipt_run_count += 1
                            verified_reading_count += len(readings)
                    evaluated_run_count = 0
                    if verified_run_ids:
                        run_marks = ",".join("?" for _ in verified_run_ids)
                        evaluated_run_count = int(
                            connection.execute(
                                """SELECT COUNT(*) FROM outcome_evaluations
                                   WHERE subject_id=? AND source_type='research'
                                     AND source_id IN ("""
                                + run_marks
                                + ")",
                                (subject_id, *verified_run_ids),
                            ).fetchone()[0]
                        )
                    if evaluated_run_count:
                        behavior_state = "research_outcome_evaluated"
                    elif verified_reading_count:
                        behavior_state = "verified_reading_observed"
                    elif verified_run_ids:
                        behavior_state = "integrity_verified_without_reading_evidence"
                    elif run_rows:
                        behavior_state = "research_records_unverified"
                    else:
                        behavior_state = "no_post_review_research_observed"
                    behavior_feedback.append(
                        {
                            "topic_id": topic_id,
                            "reviewed_at": review_at,
                            "disposition": disposition,
                            "behavior_state": behavior_state,
                            "research_run_count": len(run_rows),
                            "integrity_verified_run_count": len(verified_run_ids),
                            "unverified_run_count": unverified_run_count,
                            "reading_receipt_run_count": reading_receipt_run_count,
                            "verified_reading_count": verified_reading_count,
                            "evaluated_run_count": evaluated_run_count,
                            "no_action_is_not_disinterest": behavior_state
                            == "no_post_review_research_observed",
                        }
                    )

        source_distribution: dict[str, dict[str, int]] = {}
        analyzed_observations = 0
        for row in observations:
            source_type = str(row["source_type"])
            bucket = source_distribution.setdefault(
                source_type, {"new": 0, "analyzed": 0, "rejected": 0, "total": 0}
            )
            status = str(row["status"])
            bucket[status] = int(bucket.get(status, 0)) + int(row["observation_count"])
            bucket["total"] += int(row["observation_count"])
            if status == "analyzed":
                analyzed_observations += int(row["observation_count"])

        resolved_scores = [
            float(row["brier_score"])
            for row in predictions
            if row["status"] == "resolved" and row["brier_score"] is not None
        ]
        active_statuses = {"active", "accepted", "gathering", "proposed", "evolving"}
        return {
            "schema": "CognitiveActivitySummaryV1",
            "schema_version": 1,
            "subject_id": subject_id,
            "window_days": bounded_days,
            "window_started_at": cutoff_iso,
            "generated_at": current.isoformat(),
            "current_research_topics": [dict(row) for row in topics],
            "recent_topic_changes": [dict(row) for row in recent_topics],
            "recent_interest_changes": interest_changes[:30],
            "interest_behavior_feedback": behavior_feedback[:30],
            "research_activity": {
                "search_runs": len(searches),
                "status_counts": status_counts,
                "method_counts": method_counts,
                "reported_result_rows": result_rows,
                "accepted_source_count": accepted_sources,
                "observations": analyzed_observations,
                "analyzed_observations": analyzed_observations,
                "observed_source_count": sum(
                    int(row["source_count"]) for row in observations if row["status"] == "analyzed"
                ),
                "source_type_distribution": source_distribution,
                "evidence_backed_outcome_source_count": verified_results,
            },
            "research_outcomes": {
                "evaluation_count": len(outcomes),
                "outcome_counts": outcome_counts,
                "confidence_revision_count": confidence_revisions,
                "unknown_evidence_count": outcome_counts.get("unknown", 0),
            },
            "knowledge_revision": {
                "prediction_count": len(predictions),
                "resolved_prediction_count": sum(
                    row["status"] == "resolved" for row in predictions
                ),
                "reviewed_prediction_count": sum(
                    int(row["review_count"]) > 0 for row in predictions
                ),
                "mean_resolved_brier_score": (
                    sum(resolved_scores) / len(resolved_scores) if resolved_scores else None
                ),
            },
            "strategy_feedback": [dict(row) for row in strategies[:20]],
            "topic_lifecycle": {
                "active_or_committed_count": sum(
                    row["status"] in active_statuses for row in topics
                ),
                "paused_count": sum(row["status"] == "paused" for row in topics),
                "completed_count": sum(row["status"] == "completed" for row in topics),
                "released_or_withdrawn_count": sum(
                    row["status"] in {"withdrawn", "deferred"} for row in topics
                ),
                "evidence_state": "sufficient" if outcomes or searches else "insufficient_evidence",
            },
            "interpretation_policy": {
                "non_action_is_not_disinterest": True,
                "model_explanations_are_not_behavior_evidence": True,
                "cost_metric": "unavailable_without_token_or_currency_usage",
            },
        }

    def projects_view(self, subject_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 1_000))
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT p.project_id, p.goal_id, g.title AS goal_title, p.project_type,
                          p.title, p.purpose, p.deliverable, p.acceptance_criteria_json,
                          p.size_class, p.estimated_duration_hours, p.status, p.progress,
                          p.current_phase_id, p.created_at, p.updated_at,
                          ph.title AS current_phase_title, ph.position AS current_phase_position,
                          (SELECT COUNT(*) FROM autonomous_project_phases all_ph
                           WHERE all_ph.project_id = p.project_id) AS phase_count,
                          (SELECT COUNT(*) FROM autonomous_project_assistance_requests ar
                           WHERE ar.project_id = p.project_id AND ar.status = 'open')
                           AS open_help_count,
                          (SELECT COUNT(*) FROM autonomous_project_executions ex
                           WHERE ex.project_id = p.project_id) AS execution_count,
                          (SELECT ex.status FROM autonomous_project_executions ex
                           WHERE ex.project_id = p.project_id
                           ORDER BY ex.created_at DESC, ex.execution_id DESC LIMIT 1)
                           AS latest_execution_status
                   FROM autonomous_projects p JOIN goals g ON g.goal_id = p.goal_id
                   LEFT JOIN autonomous_project_phases ph ON ph.phase_id = p.current_phase_id
                   WHERE p.subject_id = ?
                   ORDER BY CASE p.status WHEN 'active' THEN 0 WHEN 'planned' THEN 1
                       WHEN 'blocked' THEN 2 WHEN 'paused' THEN 3 ELSE 4 END,
                       p.updated_at DESC, p.project_id DESC LIMIT ?""",
                (subject_id, bounded),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["acceptance_criteria"] = json.loads(item.pop("acceptance_criteria_json"))
            result.append(item)
        return result

    def interactions_view(self, subject_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        from .delivery_view import communication_view

        bounded = max(1, min(limit, 1_000))
        with self.database.read_transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM interactions WHERE subject_id=? "
                "ORDER BY created_at DESC,interaction_id DESC LIMIT ?",
                (subject_id, bounded),
            ).fetchall()
            result = []
            for row in rows:
                record = InteractionStore._from_row(row)
                if record.direction != "outgoing" or not record.channel.startswith("public:"):
                    continue
                result.append(
                    {
                        "interaction_id": record.interaction_id,
                        "direction": record.direction,
                        "kind": record.kind,
                        "channel": record.channel,
                        "counterparty": record.counterparty,
                        "content": record.content,
                        "related_interaction_id": record.related_interaction_id,
                        "status": record.status,
                        "created_at": record.created_at,
                        "decided_at": record.decided_at,
                        **communication_view(connection, row),
                    }
                )
            return result

    def public_posts_view(self, subject_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return only moderated public posts; no author identity beyond its label."""
        return [
            {
                "post_id": post.post_id,
                "kind": post.kind,
                "title": post.title,
                "content": post.content,
                "author_label": post.author_label,
                "author_provenance": post.author_provenance,
                "published_at": post.published_at,
            }
            for post in PublicPostStore(self.database).public(subject_id, limit=limit)
        ]


# The public class attribute remains a compatibility view. Query construction
# uses this private immutable tuple so later reassignment cannot alter SQL shape.
_RUNTIME_LOG_SOURCE_CATALOG = PublicProjection.RUNTIME_LOG_SOURCES
