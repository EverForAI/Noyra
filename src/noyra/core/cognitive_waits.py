"""Terminal business ownership of cognitive waits; no model or budget operations.

All mutations receive the caller's BEGIN IMMEDIATE connection.  A cancelled
wait is retained evidence, not a successful model call or released reservation.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection
from typing import Any

from .errors import IntegrityError
from .types import canonical_json, content_hash, new_id

WAIT_FIELDS = (
    "task_id",
    "subject_id",
    "pool",
    "purpose",
    "status",
    "reason_code",
    "retry_count",
    "next_retry_at",
    "first_waited_at",
    "updated_at",
)


def self_model_wait_version(purpose: str) -> int | None:
    match = re.fullmatch(r"self_model:([1-9][0-9]{0,8}):[0-9a-f]{16}", purpose)
    return int(match[1]) if match else None


def _failed_expression_receipt(
    connection: sqlite3.Connection, subject_id: str, purpose: str
) -> str | None:
    # Never infer completion from a later round number. Match one failed call
    # to its deterministic terminal receipt, and refuse ambiguous histories.
    action_id = None
    if re.fullmatch(r"expression_plan:(?:0|[1-9][0-9]{0,8})", purpose):
        expected = "model_failed"
    elif purpose.startswith("expression_review:"):
        action_id = purpose.partition(":")[2]
        action = connection.execute(
            "SELECT idempotency_key FROM actions WHERE subject_id=? AND action_id=? "
            "AND tool='autonomous_expression' AND status='cancelled'",
            (subject_id, action_id),
        ).fetchone()
        if not action or not action[0].startswith("expression:"):
            return None
        planner = action[0].removeprefix("expression:")
        if not connection.execute(
            "SELECT 1 FROM model_calls WHERE subject_id=? AND call_id=? "
            "AND status='succeeded' AND purpose GLOB 'expression_plan:*'",
            (subject_id, planner),
        ).fetchone():
            return None
        expected = "review_failed"
    else:
        return None
    calls = connection.execute(
        "SELECT call_id,status FROM model_calls WHERE subject_id=? AND purpose=? LIMIT 2",
        (subject_id, purpose),
    ).fetchall()
    if len(calls) != 1 or calls[0][1] != "failed":
        return None
    if action_id is None:
        planner = calls[0][0]
    event = connection.execute(
        "SELECT payload_hash,payload_json,payload_archive_key FROM events WHERE subject_id=? "
        "AND event_id=? AND event_type='expression_round_terminal' AND source='subject'",
        (subject_id, "evt_expression_done_" + content_hash(planner)),
    ).fetchone()
    if not event or event[2] is not None:
        return None
    payload = {"planner_call_id": planner, "status": expected, "action_id": action_id}
    if event[0] != content_hash(payload) or event[1] != canonical_json(payload):
        return None
    return "parent_expression_" + expected


def _superseded_motivation(connection: sqlite3.Connection, subject: str, purpose: str) -> bool:
    from noyra.cognition.motivation import MotivationDevelopment

    match = re.fullmatch(r"motivation_development:(0|[1-9][0-9]{0,8}):[a-f0-9]{16}", purpose)
    if not match:
        return False
    calls = connection.execute(
        "SELECT status FROM model_calls WHERE subject_id=? AND purpose=? LIMIT 2",
        (subject, purpose),
    ).fetchall()
    if len(calls) != 1 or calls[0][0] != "failed":
        return False
    index = match[1]
    reviews = connection.execute(
        "SELECT r.*, c.purpose AS call_purpose FROM motivation_reviews r "
        "LEFT JOIN model_calls c ON c.call_id=r.model_call_id "
        "WHERE r.subject_id=? AND r.idempotency_key GLOB ? LIMIT 2",
        (subject, f"motivation-development:{index}:*"),
    ).fetchall()
    if len(reviews) != 1:
        return False
    row = reviews[0]
    suffix = f"{index}:{row['source_state_hash'][:16]}"
    if (
        row["idempotency_key"] != "motivation-development:" + suffix
        or row["call_purpose"] != "motivation_development:" + suffix
    ):
        return False
    MotivationDevelopment.verify_review_call(connection, subject, row)
    return True


def terminal_wait_reason(
    connection: sqlite3.Connection, subject_id: str, purpose: str
) -> str | None:
    kind, separator, parent_id = purpose.partition(":")
    if not separator or not parent_id:
        return None
    if kind == "motivation_development":
        return (
            "motivation_round_committed"
            if _superseded_motivation(connection, subject_id, purpose)
            else None
        )
    if kind in {"expression_plan", "expression_review"}:
        return _failed_expression_receipt(connection, subject_id, purpose)
    if kind == "self_model":
        # Context hashes can change while waiting. A committed version is unique
        # per subject, so none of its earlier contexts can still be committed.
        version = self_model_wait_version(purpose)
        if (
            version is not None
            and connection.execute(
                "SELECT 1 FROM self_models WHERE subject_id=? AND version=?",
                (subject_id, version),
            ).fetchone()
            is not None
        ):
            return "self_model_version_committed"
    elif kind == "sleep_reflection":
        row = connection.execute(
            "SELECT status,reflection_event_id FROM sleep_runs WHERE subject_id=? AND sleep_id=?",
            (subject_id, parent_id),
        ).fetchone()
        if row is not None:
            if row["status"] in {"complete", "failed"}:
                return f"parent_sleep_{row['status']}"
            if row["reflection_event_id"] is not None:
                return "sleep_reflection_committed"
    elif kind == "world_cognition":
        row = connection.execute(
            "SELECT status FROM observations WHERE subject_id=? AND observation_id=?",
            (subject_id, parent_id),
        ).fetchone()
        if row is not None and row["status"] in {"analyzed", "rejected"}:
            return f"parent_observation_{row['status']}"
    return None


def insert_wait_revision(
    connection: sqlite3.Connection,
    task_id: str,
    status: str,
    reason_code: str,
    retry_count: int,
    next_retry_at: str,
    now: str,
) -> None:
    payload = {
        "task_id": task_id,
        "status": status,
        "reason_code": reason_code,
        "retry_count": retry_count,
        "next_retry_at": next_retry_at,
        "created_at": now,
    }
    connection.execute(
        "INSERT INTO waiting_cognitive_task_revisions("
        "revision_id,task_id,status,reason_code,retry_count,next_retry_at,state_hash,created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            new_id("cwaitrev"),
            task_id,
            status,
            reason_code,
            retry_count,
            next_retry_at,
            content_hash(payload),
            now,
        ),
    )


def validate_wait(connection: sqlite3.Connection, row: Any) -> None:
    """Refuse to overwrite inconsistent evidence, including earlier revisions."""
    payload = {key: row[key] for key in WAIT_FIELDS}
    if row["state_hash"] != content_hash(payload):
        raise IntegrityError("waiting cognitive task hash mismatch")
    # Stream complete evidence in constant memory. An arbitrary history-length
    # cap must not prevent a legitimate business task from reaching its terminal
    # state. Maintenance callers separately enforce a SQL progress budget.
    revisions = connection.execute(
        "SELECT * FROM waiting_cognitive_task_revisions WHERE task_id=? ORDER BY rowid",
        (row["task_id"],),
    )
    first_created_at = None
    previous = None
    for revision in revisions:
        if first_created_at is None:
            first_created_at = revision["created_at"]
        state = {
            key: revision[key]
            for key in (
                "task_id",
                "status",
                "reason_code",
                "retry_count",
                "next_retry_at",
                "created_at",
            )
        }
        if revision["state_hash"] != content_hash(state):
            raise IntegrityError("waiting cognitive task revision hash mismatch")
        status, count = revision["status"], revision["retry_count"]
        if status not in {"waiting", "resolved", "cancelled"} or type(count) is not int:
            raise IntegrityError("invalid waiting cognitive task revision")
        if previous is None:
            valid = status == "waiting" and count == 1
        elif status == "waiting":
            valid = count == previous["retry_count"] + 1
        else:
            valid = (
                previous["status"] == "waiting"
                and count == previous["retry_count"]
                and revision["next_retry_at"] == previous["next_retry_at"]
            )
        if not valid:
            raise IntegrityError("waiting cognitive task revision sequence invalid")
        previous = revision
    if previous is None:
        raise IntegrityError("waiting cognitive task history missing")
    if (
        any(
            row[key] != previous[key]
            for key in ("status", "reason_code", "retry_count", "next_retry_at")
        )
        or row["first_waited_at"] != first_created_at
        or row["updated_at"] != previous["created_at"]
    ):
        raise IntegrityError("waiting cognitive task current state mismatch")


def cancel_terminal_waits(
    connection: sqlite3.Connection,
    subject_id: str,
    purpose: str,
    *,
    now: str,
    task_ids: Collection[str] | None = None,
) -> int:
    """Close only waits with positive terminal-parent evidence in this transaction."""
    reason = terminal_wait_reason(connection, subject_id, purpose)
    if reason is None:
        return 0
    rows = connection.execute(
        "SELECT * FROM waiting_cognitive_tasks WHERE subject_id=? AND purpose=? "
        "AND status='waiting'",
        (subject_id, purpose),
    ).fetchall()
    if rows and reason == "self_model_version_committed":
        validate_self_model_parent(connection, subject_id, purpose)
    cancelled = 0
    for row in rows:
        if task_ids is not None and row["task_id"] not in task_ids:
            continue
        validate_wait(connection, row)
        payload = {key: row[key] for key in WAIT_FIELDS}
        payload.update(status="cancelled", reason_code=reason, updated_at=now)
        connection.execute(
            "UPDATE waiting_cognitive_tasks SET status='cancelled',reason_code=?,"
            "updated_at=?,state_hash=? WHERE task_id=? AND status='waiting'",
            (reason, now, content_hash(payload), row["task_id"]),
        )
        insert_wait_revision(
            connection,
            row["task_id"],
            "cancelled",
            reason,
            row["retry_count"],
            row["next_retry_at"],
            now,
        )
        cancelled += 1
    return cancelled


def validate_self_model_parent(
    connection: sqlite3.Connection, subject_id: str, purpose: str
) -> None:
    from noyra.cognition.self_model import OperationalSelfModel

    version = self_model_wait_version(purpose)
    row = connection.execute(
        "SELECT * FROM self_models WHERE subject_id=? AND version=?", (subject_id, version)
    ).fetchone()
    if row is None:
        raise IntegrityError("self-model parent missing")
    OperationalSelfModel._from_row(row)
    OperationalSelfModel._verify_sources(connection, row)
    if row["idempotency_key"] != f"self-model:{version}:{row['source_state_hash']}":
        raise IntegrityError("self-model parent key mismatch")


# Indexed parent primary-key lookups. Missing parents are not terminal evidence.
WAIT_JOINS = """
 LEFT JOIN sleep_runs s ON substr(w.purpose,1,17)='sleep_reflection:'
   AND s.sleep_id=substr(w.purpose,18) AND s.subject_id=w.subject_id
 LEFT JOIN observations o ON substr(w.purpose,1,16)='world_cognition:'
   AND o.observation_id=substr(w.purpose,17) AND o.subject_id=w.subject_id
 LEFT JOIN self_models m ON m.subject_id=w.subject_id
   AND m.version=CAST(substr(w.purpose,12,length(w.purpose)-28) AS INTEGER)
   AND m.version BETWEEN 1 AND 999999999
   AND w.purpose='self_model:'||m.version||':'||substr(w.purpose,-16)
   AND substr(w.purpose,-16) NOT GLOB '*[^0-9a-f]*'
"""
TERMINAL_WAIT = """(
 s.status IN ('complete','failed') OR s.reflection_event_id IS NOT NULL
 OR o.status IN ('analyzed','rejected') OR m.version IS NOT NULL
)"""
MISSING_WAIT_PARENT = """(
 (substr(w.purpose,1,17)='sleep_reflection:' AND s.sleep_id IS NULL)
 OR (substr(w.purpose,1,16)='world_cognition:' AND o.observation_id IS NULL)
)"""


def wait_counts(connection: sqlite3.Connection, subject_id: str, pool: str) -> dict[str, int]:
    row = connection.execute(
        "SELECT COUNT(*) AS recorded, "
        f"COALESCE(SUM(CASE WHEN {TERMINAL_WAIT} THEN 1 ELSE 0 END),0) AS terminal, "
        f"COALESCE(SUM(CASE WHEN {MISSING_WAIT_PARENT} THEN 1 ELSE 0 END),0) AS missing "
        f"FROM waiting_cognitive_tasks w {WAIT_JOINS} "
        "WHERE w.subject_id=? AND w.pool=? AND w.status='waiting'",
        (subject_id, pool),
    ).fetchone()
    cancelled = connection.execute(
        "SELECT COUNT(*) FROM waiting_cognitive_tasks "
        "WHERE subject_id=? AND pool=? AND status='cancelled'",
        (subject_id, pool),
    ).fetchone()[0]
    return {
        "pending_wait_count": row["recorded"] - row["terminal"],
        "recorded_wait_count": row["recorded"],
        "terminal_parent_wait_count": row["terminal"],
        "missing_parent_wait_count": row["missing"],
        "cancelled_wait_count": cancelled,
    }
