"""Audited, bounded terminal-wait repair. Preview is read-only and WAL-aware.

Run ``python -m noyra.cognitive_wait_maintenance --help``. No migration,
provider, wake-up, model reconciliation, or budget settlement is performed.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from noyra.core.cognitive_waits import (
    cancel_terminal_waits,
    terminal_wait_reason,
    validate_self_model_parent,
    validate_wait,
)
from noyra.core.database import Database
from noyra.core.errors import IntegrityError, SchemaContractError
from noyra.core.events import EventStore
from noyra.core.types import content_hash, utc_now

MAX_BATCH = 100
SQL_SECONDS = 2.0


class _MaintenanceDatabase(Database):
    def _connect(self) -> sqlite3.Connection:
        connection = super()._connect()
        connection.execute("PRAGMA busy_timeout=200")
        deadline = time.monotonic() + SQL_SECONDS
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        return connection


@contextmanager
def preview_connection(path: Path) -> Iterator[sqlite3.Connection]:
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError("database_not_a_file")
    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=0.2, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=200")
        deadline = time.monotonic() + SQL_SECONDS
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        connection.execute("BEGIN")
        yield connection
    finally:
        connection.close()


def _validate_parent(connection: sqlite3.Connection, subject_id: str, purpose: str) -> None:
    """Check terminal status evidence, rather than trusting a bare status edit."""
    kind, _, parent_id = purpose.partition(":")
    if kind == "self_model":
        validate_self_model_parent(connection, subject_id, purpose)
    elif kind == "sleep_reflection":
        from noyra.sleep.engine import SLEEP_TRANSITIONS
        from noyra.sleep.integrity import SleepIntegrity

        row = connection.execute(
            "SELECT * FROM sleep_runs WHERE sleep_id=? AND subject_id=?",
            (parent_id, subject_id),
        ).fetchone()
        if row is None:
            raise IntegrityError("sleep parent missing")
        SleepIntegrity._sleep_run_from_row(row)
        transitions = connection.execute(
            "SELECT * FROM sleep_transitions WHERE sleep_id=? ORDER BY rowid LIMIT 9",
            (parent_id,),
        ).fetchall()
        previous = None
        for transition in transitions:
            payload = {key: transition[key] for key in ("from_status", "to_status", "reason")}
            allowed = (
                transition["to_status"] == "winding_down"
                if previous is None
                else transition["to_status"] in SLEEP_TRANSITIONS.get(previous, frozenset())
            )
            if (
                not allowed
                or transition["from_status"] != previous
                or transition["state_hash"] != content_hash(payload)
            ):
                raise IntegrityError("sleep parent transition mismatch")
            previous = transition["to_status"]
        if not transitions or previous != row["status"] or len(transitions) > 8:
            raise IntegrityError("sleep parent state mismatch")
        if row["reflection_event_id"] is not None:
            reflection = connection.execute(
                "SELECT * FROM sleep_reflections WHERE sleep_id=?", (parent_id,)
            ).fetchone()
            if reflection is None or reflection["event_id"] != row["reflection_event_id"]:
                raise IntegrityError("sleep reflection parent mismatch")
            SleepIntegrity._verify_reflection(connection, reflection, subject_id)
            event = connection.execute(
                "SELECT subject_id,event_type FROM events WHERE event_id=?",
                (row["reflection_event_id"],),
            ).fetchone()
            if (
                event is None
                or event["subject_id"] != subject_id
                or event["event_type"] != "sleep_reflection"
            ):
                raise IntegrityError("sleep reflection event mismatch")
        if row["version"] != len(transitions) + int(row["reflection_event_id"] is not None):
            raise IntegrityError("sleep parent version mismatch")
        if row["status"] in {"deep_sleep", "waking", "complete"}:
            checkpoint = connection.execute(
                "SELECT subject_id FROM state_snapshots WHERE snapshot_id=?",
                (row["checkpoint_id"],),
            ).fetchone()
            if checkpoint is None or checkpoint["subject_id"] != subject_id:
                raise IntegrityError("sleep parent checkpoint mismatch")
    elif kind == "world_cognition":
        from noyra.world.store import ObservationStore

        transitions = connection.execute(
            "SELECT * FROM observation_status_transitions WHERE observation_id=? "
            "ORDER BY rowid LIMIT 3",
            (parent_id,),
        ).fetchall()
        previous = None
        for transition in transitions:
            if transition["from_status"] != previous or transition[
                "state_hash"
            ] != ObservationStore._transition_hash(
                transition["from_status"], transition["to_status"], transition["reason"]
            ):
                raise IntegrityError("observation parent transition mismatch")
            previous = transition["to_status"]
        parent = connection.execute(
            "SELECT status FROM observations WHERE observation_id=? AND subject_id=?",
            (parent_id, subject_id),
        ).fetchone()
        if (
            parent is None
            or len(transitions) != 2
            or transitions[0]["to_status"] != "new"
            or previous != parent["status"]
            or previous not in {"analyzed", "rejected"}
        ):
            raise IntegrityError("observation parent state mismatch")


def inspect_waits(
    connection: sqlite3.Connection,
    path: Path,
    subject_id: str,
    *,
    limit: int = MAX_BATCH,
    after_task_id: str = "",
) -> dict[str, Any]:
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise ValueError("invalid_batch_limit")
    if not subject_id.strip() or len(after_task_id) > 200:
        raise ValueError("invalid_subject_or_cursor")
    if (
        connection.execute(
            "SELECT 1 FROM subject_identity WHERE subject_id=?", (subject_id,)
        ).fetchone()
        is None
    ):
        raise ValueError("subject_not_found")
    rows = connection.execute(
        "SELECT * FROM waiting_cognitive_tasks WHERE subject_id=? AND status='waiting' "
        "AND task_id>? ORDER BY task_id LIMIT ?",
        (subject_id, after_task_id, limit + 1),
    ).fetchall()
    candidates = []
    fingerprint = []
    for row in rows[:limit]:
        reason = terminal_wait_reason(connection, subject_id, row["purpose"])
        fingerprint.append((row["task_id"], row["state_hash"], reason))
        if reason is not None:
            validate_wait(connection, row)
            _validate_parent(connection, subject_id, row["purpose"])
            candidates.append(
                {
                    "task_id": row["task_id"],
                    "pool": row["pool"],
                    "purpose": row["purpose"],
                    "cancel_reason": reason,
                }
            )
    plan = {
        "database": str(path.resolve()),
        "subject_id": subject_id,
        "limit": limit,
        "after_task_id": after_task_id,
        "rows": fingerprint,
    }
    return {
        "format": "noyra-terminal-wait-repair/v1",
        "mode": "preview",
        "subject_id": subject_id,
        "scanned": min(limit, len(rows)),
        "eligible": len(candidates),
        "candidates": candidates,
        "next_cursor": rows[limit - 1]["task_id"] if len(rows) > limit else None,
        "plan_hash": content_hash(plan),
        "model_calls_and_budgets_modified": False,
    }


def _wait_hint(connection: sqlite3.Connection, subject: str, purpose: str) -> str:
    """Progress hints are never proof of completion or permission to replay."""
    kind, _, suffix = purpose.partition(":")
    if kind == "expression_review" and suffix:
        row = connection.execute(
            "SELECT status FROM actions WHERE subject_id=? AND action_id=? "
            "AND tool='autonomous_expression'",
            (subject, suffix),
        ).fetchone()
        if row and row[0] in {"cancelled", "failed", "succeeded"}:
            return "terminal_action_review"
    if kind == "expression_plan" and re.fullmatch(r"0|[1-9][0-9]{0,8}", suffix):
        completed = connection.execute(
            "SELECT COUNT(*) FROM events WHERE subject_id=? "
            "AND event_type='expression_round_terminal'",
            (subject,),
        ).fetchone()[0]
        if int(suffix) < completed:
            return "older_expression_round"
    if kind == "motivation_development" and re.fullmatch(
        r"(?:0|[1-9][0-9]{0,8}):[a-f0-9]{16}", suffix
    ):
        completed = connection.execute(
            "SELECT COUNT(*) FROM motivation_reviews WHERE subject_id=?", (subject,)
        ).fetchone()[0]
        if int(suffix.partition(":")[0]) < completed:
            return "older_motivation_round"
    return "needs_review"


def governance_summary(connection: sqlite3.Connection, subject_id: str) -> dict[str, Any]:
    """Report aggregate review capacity, not goal text or provider responses."""
    from noyra.cognition.goal_evidence import WORLD_TRIGGER, candidate_sources
    from noyra.cognition.governance import governance_blocked

    runs, latest = connection.execute(
        "SELECT COUNT(*),MAX(created_at) FROM goal_governance_runs WHERE subject_id=?",
        (subject_id,),
    ).fetchone()
    purpose = f"goal_governance:{runs}"
    unknown = connection.execute(
        "SELECT COUNT(*) FROM model_calls WHERE subject_id=? "
        "AND purpose GLOB 'goal_governance:*' AND status='unknown'",
        (subject_id,),
    ).fetchone()[0]
    rows = connection.execute(
        "SELECT status,origin,COUNT(*) AS total,COUNT(*) FILTER (WHERE ? IS NULL "
        "OR julianday(created_at)>julianday(?)) AS created_since_commit "
        "FROM goals WHERE subject_id=? AND origin!='human_proposal' AND status IN "
        "('candidate','active','paused','reconsidering') GROUP BY status,origin ORDER BY 1,2",
        (latest, latest, subject_id),
    )
    return {
        "candidate_sources": candidate_sources(connection, subject_id),
        "world_trigger_candidates": dict(
            connection.execute(
                f"""WITH resolved AS (
                SELECT g.current_revision, {WORLD_TRIGGER} AS trigger_id
                FROM goals g JOIN goal_revisions r ON r.goal_id=g.goal_id AND r.revision_number=1
                WHERE g.subject_id=? AND g.status='candidate' AND g.origin='self'
                AND g.origin_evidence='created' AND json_valid(r.causal_source_ids_json)
            ) SELECT count(trigger_id) AS resolved_count, count(DISTINCT trigger_id) AS events,
                count(trigger_id) FILTER (WHERE current_revision=1) AS first_revision
                FROM resolved""",
                (subject_id,),
            ).fetchone()
        ),
        "committed_rounds": runs,
        "unknown_calls": unknown,
        "blocked_direct": governance_blocked(connection, subject_id, purpose, routed=False),
        "blocked_routed": governance_blocked(connection, subject_id, purpose, routed=True),
        "autonomous_goals": [dict(row) for row in rows],
    }


def exploration_summary(connection: sqlite3.Connection, subject_id: str) -> dict[str, Any]:
    """Separate scheduled sources, trial evidence and independent planner holds."""
    from noyra.cognition.discovery import exposure

    candidates = connection.execute(
        "SELECT CASE WHEN r.reason GLOB 'autonomous reading hold;*' THEN 'hold' "
        "WHEN r.reason GLOB 'autonomous reading abandon;*' THEN 'abandon' "
        "WHEN r.reason GLOB 'autonomous * discovery; not yet read' THEN 'discovery' "
        "ELSE 'other' END AS disposition, "
        "CASE WHEN p.source_id IS NULL THEN 'no_poll_record' "
        "WHEN p.outcome='failed' THEN 'last_failed' ELSE 'last_success' END AS poll, "
        "COUNT(*) AS total FROM world_sources w LEFT JOIN world_source_revisions r "
        "ON r.source_id=w.source_id AND r.revision_number=w.current_revision "
        "LEFT JOIN world_poll_state p ON p.source_id=w.source_id AND p.subject_id=w.subject_id "
        "WHERE w.subject_id=? AND w.status='candidate' GROUP BY 1,2 ORDER BY 1,2",
        (subject_id,),
    ).fetchall()
    unknown = connection.execute(
        "SELECT COUNT(*) FROM model_calls WHERE subject_id=? AND status='unknown' "
        "AND purpose GLOB 'research_plan:*' AND purpose NOT GLOB 'research_plan:*:*'",
        (subject_id,),
    ).fetchone()[0]
    return {
        "recent_observations": exposure(connection, subject_id),
        "candidate_lifecycle": [dict(row) for row in candidates],
        "independent_planner_unknown_calls": unknown,
    }


def world_output_summary(connection: sqlite3.Connection, subject_id: str) -> dict[str, int]:
    """Last 100 world calls, not all-time or page totals. Count each receipt once."""
    calls = connection.execute(
        "SELECT call_id,purpose,status,error_code FROM model_calls WHERE subject_id=? "
        "AND purpose GLOB 'world_cognition:*' ORDER BY rowid DESC LIMIT 100",
        (subject_id,),
    ).fetchall()
    result = dict(
        calls=len(calls),
        attempts=0,
        succeeded=0,
        invalid=0,
        unknown=0,
        committed=0,
        analyzed=0,
        with_claims=0,
        unverified_receipts=0,
    )
    for call_id, purpose, status, error in calls:
        result["attempts"] += connection.execute(
            "SELECT count(*) FROM model_attempts WHERE subject_id=? AND call_id=?",
            (subject_id, call_id),
        ).fetchone()[0]
        result["invalid"] += int(status == "failed" and error == "structured_output_invalid")
        result["unknown"] += int(status == "unknown")
        if status != "succeeded":
            continue
        result["succeeded"] += 1
        oid = purpose.partition(":")[2]
        receipt = "evt_world_commit_" + content_hash([subject_id, oid])
        row = connection.execute(
            "SELECT o.status, CASE WHEN e.payload_archive_key IS NULL AND "
            "length(CAST(e.payload_json AS BLOB)) <= 16384 THEN e.payload_json END, "
            "e.payload_hash FROM events e JOIN observations o "
            "ON o.subject_id=e.subject_id AND o.observation_id=? WHERE e.event_id=? "
            "AND e.subject_id=? AND e.event_type='cognition_committed' "
            "AND e.source='cognition_supervisor'",
            (oid, receipt, subject_id),
        ).fetchone()
        if row is None or row[1] is None:
            result["unverified_receipts"] += 1
            continue
        payload = json.loads(row[1])
        if not isinstance(payload, dict) or content_hash(payload) != row[2]:
            raise IntegrityError("world receipt mismatch")
        if payload.get("model_call_id") != call_id or payload.get("observation_id") != oid:
            result["unverified_receipts"] += 1
            continue
        result["committed"] += 1
        result["analyzed"] += int(row[0] == "analyzed")
        result["with_claims"] += int(bool(payload.get("claim_ids")))
    return result


def diagnose_waits(
    connection: sqlite3.Connection,
    path: Path,
    subject_id: str,
    *,
    limit: int = MAX_BATCH,
    after_task_id: str = "",
) -> dict[str, Any]:
    """Summarize one preview page without exposing purposes, URLs or model data."""
    from noyra.cognition.output_window import output_window

    plan = inspect_waits(connection, path, subject_id, limit=limit, after_task_id=after_task_id)
    eligible = {entry["task_id"] for entry in plan["candidates"]}
    categories: Counter[str] = Counter()
    quarantined = 0
    for row in connection.execute(
        "SELECT * FROM waiting_cognitive_tasks WHERE subject_id=? AND status='waiting' "
        "AND task_id>? ORDER BY task_id LIMIT ?",
        (subject_id, after_task_id, limit),
    ):
        validate_wait(connection, row)
        unknown = row["reason_code"] == "model_outcome_unknown_quarantined" or bool(
            connection.execute(
                "SELECT 1 FROM model_calls WHERE subject_id=? AND purpose=? "
                "AND status='unknown' LIMIT 1",
                (subject_id, row["purpose"]),
            ).fetchone()
        )
        quarantined += int(unknown)
        if row["task_id"] in eligible:
            categories["terminal_parent"] += 1
        elif unknown:
            categories["unknown_outcome"] += 1
        else:
            categories[_wait_hint(connection, subject_id, row["purpose"])] += 1

    sources = connection.execute(
        "SELECT w.status, COUNT(*) AS total, COUNT(p.last_attempt_at) AS polled, "
        "COUNT(p.last_success_at) AS successful FROM world_sources w "
        "LEFT JOIN world_poll_state p ON p.source_id=w.source_id AND p.subject_id=w.subject_id "
        "WHERE w.subject_id=? GROUP BY w.status",
        (subject_id,),
    )
    return {
        "mode": "diagnose",
        "recent_output_by_family": output_window(connection, subject_id),
        "recent_world_calls": world_output_summary(connection, subject_id),
        "scanned": plan["scanned"],
        "next_cursor": plan["next_cursor"],
        "wait_categories": dict(categories),
        "unknown_including_terminal": quarantined,
        "world_sources_subject_totals": [dict(row) for row in sources],
        "exploration_subject_totals": exploration_summary(connection, subject_id),
        "governance_subject_totals": governance_summary(connection, subject_id),
    }


def repair_waits(
    path: Path,
    subject_id: str,
    *,
    expected_plan: str,
    reason: str,
    limit: int = MAX_BATCH,
    after_task_id: str = "",
) -> dict[str, Any]:
    if not re.fullmatch(r"[a-f0-9]{64}", expected_plan):
        raise ValueError("preview_plan_required")
    if not reason.strip() or len(reason) > 500:
        raise ValueError("operator_reason_required")
    path = path.resolve(strict=True)
    # No initialization, migration, immutable reads, accounting bypass, or service startup.
    database = _MaintenanceDatabase(path, initialize=False)
    events = EventStore(database)
    with database.transaction() as connection:
        # Reject a busy writer before schema work, then validate the exact
        # transaction being repaired so another writer cannot invalidate it.
        # Schema validation keeps its own original SQL stage budget.
        deadline = time.monotonic() + SQL_SECONDS
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        database._validate_schema_contract_connection(connection, strict=True, persist_marker=False)
        connection.execute("PRAGMA busy_timeout=200")
        deadline = time.monotonic() + SQL_SECONDS
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        plan = inspect_waits(connection, path, subject_id, limit=limit, after_task_id=after_task_id)
        if plan["plan_hash"] != expected_plan:
            raise ValueError("preview_stale_rerun_required")
        now = utc_now()
        cancelled = 0
        for item in plan["candidates"]:
            # A second pool with the same purpose may belong to a later page.
            cancelled += cancel_terminal_waits(
                connection,
                subject_id,
                item["purpose"],
                now=now,
                task_ids=(item["task_id"],),
            )
        event_id = None
        if cancelled:
            event_id = events._append_connection(
                connection,
                subject_id,
                "cognitive_wait_maintenance",
                "operator",
                {
                    "plan_hash": expected_plan,
                    "reason": reason,
                    "cancelled_task_ids": [item["task_id"] for item in plan["candidates"]],
                },
                privacy_level="private",
                causal_parent_ids=(),
                occurred_at=now,
                event_id=None,
            ).event_id
        plan.update(mode="applied", cancelled=cancelled, event_id=event_id)
        # Do not interrupt COMMIT after successful, bounded validation and writes.
        connection.set_progress_handler(None, 0)
    return plan


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--subject-id", required=True)
    parser.add_argument("--limit", type=int, default=MAX_BATCH)
    parser.add_argument("--after-task-id", default="")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument(
        "--diagnose", action="store_true", help="Read-only summary, not a repair plan"
    )
    parser.add_argument("--expect-plan", default="")
    parser.add_argument("--reason", default="")
    options = parser.parse_args()
    try:
        if options.apply:
            result = repair_waits(
                options.database,
                options.subject_id,
                expected_plan=options.expect_plan,
                reason=options.reason,
                limit=options.limit,
                after_task_id=options.after_task_id,
            )
        else:
            with preview_connection(options.database) as connection:
                inspect = diagnose_waits if options.diagnose else inspect_waits
                result = inspect(
                    connection,
                    options.database,
                    options.subject_id,
                    limit=options.limit,
                    after_task_id=options.after_task_id,
                )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    except (OSError, sqlite3.Error, IntegrityError, SchemaContractError, ValueError) as error:
        # Whitelist machine-readable reasons, never raw exception/input content.
        if isinstance(error, SchemaContractError):
            code = "schema_contract_unavailable"
        elif isinstance(error, IntegrityError):
            code = "wait_or_parent_integrity_unavailable"
        elif isinstance(error, sqlite3.Error):
            code = "database_busy_query_budget_or_schema_unavailable"
        elif isinstance(error, ValueError) and str(error) in {
            "invalid_batch_limit",
            "invalid_subject_or_cursor",
            "subject_not_found",
            "preview_plan_required",
            "operator_reason_required",
            "preview_stale_rerun_required",
            "database_not_a_file",
        }:
            code = str(error)
        else:
            code = "database_or_input_unavailable"
        parser.exit(2, json.dumps({"error": code, "batch_committed": False}) + "\n")


if __name__ == "__main__":
    main()
