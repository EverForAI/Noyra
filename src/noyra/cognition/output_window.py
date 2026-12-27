"""Operator-only recent model work. No provider content, prompts or identifiers."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable
from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash, strict_json_loads

from .work_usage import CognitiveWorkUsageProjection

_FAMILIES = {
    "world_cognition": "world",
    "intrinsic_thought": "thought",
    "sleep_reflection": "sleep",
    "research_plan": "planning",
    "expression_plan": "expression",
    "expression_review": "review",
}


def _payload(row: Any) -> dict[str, Any]:
    if not row or not row[0]:
        return {}
    data = strict_json_loads(row[0])
    if not isinstance(data, dict) or content_hash(data) != row[1]:
        raise IntegrityError("invalid cognition outcome receipt")
    return data


def _outcome(db: sqlite3.Connection, subject: str, family: str, target: str, call: str) -> str:
    """A downstream effect is a family-specific proxy, never a truth assessment."""
    if family == "world":
        row = db.execute(
            """SELECT e.payload_json,e.payload_hash,o.status FROM events e
            JOIN observations o ON o.subject_id=e.subject_id AND o.observation_id=?
            WHERE e.subject_id=? AND e.event_id=? AND e.event_type='cognition_committed'
            AND e.source='cognition_supervisor' AND e.privacy_level='private'
            AND o.injection_signals_json='[]' AND e.payload_archive_key IS NULL
            AND length(CAST(e.payload_json AS BLOB))<=16384""",
            (target, subject, "evt_world_commit_" + content_hash([subject, target])),
        ).fetchone()
        data = _payload(row)
        if row and data.get("model_call_id") == call and data.get("observation_id") == target:
            ids = data.get("claim_ids")
            if (
                not isinstance(ids, list)
                or len(ids) > 4
                or not all(isinstance(i, str) and i for i in ids)
            ):
                raise IntegrityError("invalid cognition claim references")
            if row[2] != "analyzed" or not ids:
                return "commit_only"
            # Check the first revision, not today's potentially corrected head.
            marks = ",".join("?" for _ in ids)
            linked = db.execute(
                f"""SELECT count(*) FROM world_claims c
                JOIN world_claim_revisions r ON r.claim_id=c.claim_id AND r.revision_number=1
                WHERE c.subject_id=? AND c.claim_id IN ({marks})
                AND json_array_length(r.evidence_observation_ids_json)=1
                AND json_extract(r.evidence_observation_ids_json,'$[0]')=?""",
                (subject, *ids, target),
            ).fetchone()[0]
            if linked != len(ids):
                raise IntegrityError("unbound cognition claim references")
            return "effect"
    elif family == "thought":
        agenda, _, number = target.partition(":")
        if not number.isascii() or not number.isdigit() or len(number) > 9:
            return "unverified"
        row = db.execute(
            """SELECT t.* FROM thought_episodes t JOIN thought_agenda_items a
            ON a.agenda_id=t.agenda_id AND a.subject_id=t.subject_id
            WHERE t.subject_id=? AND t.model_call_id=? AND t.agenda_id=?
            AND t.idempotency_key=? AND length(CAST(t.proposal_json AS BLOB))<=131072""",
            (subject, call, agenda, f"intrinsic-thought:{agenda}:{number}"),
        ).fetchone()
        if row:
            from .thought import IntrinsicThought

            episode = IntrinsicThought._episode_from_row(row)
            return "effect" if episode.changed_state or episode.created_goal_id else "commit_only"
        agenda_row = db.execute(
            "SELECT 1 FROM thought_agenda_items WHERE subject_id=? AND agenda_id=?",
            (subject, agenda),
        ).fetchone()
        if agenda_row:
            records = db.execute(
                "SELECT call_evidence_json FROM thought_round_closures "
                "WHERE subject_id=? AND agenda_id=? AND round_number=? "
                "AND reason='proposal_rejected' LIMIT 1",
                (subject, agenda, int(number)),
            ).fetchall()
            for record in records:
                for item in strict_json_loads(record[0]):
                    if item.get("call_id") == call and item.get("status") == "succeeded":
                        return "rejected"
    elif family == "planning":
        from .research import AutonomousResearch

        row = db.execute(
            """SELECT * FROM research_search_runs WHERE subject_id=? AND planner_call_id=?
            AND length(CAST(rounds_json AS BLOB))<=262144 AND length(CAST(plan_json AS BLOB))<=65536
            AND length(CAST(accepted_source_ids_json AS BLOB))<=16384""",
            (subject, call),
        ).fetchone()
        if row:
            readings = AutonomousResearch.verified_readings(db, subject, row)
            return "effect" if readings and row["status"] == "accepted" else "commit_only"
    elif family == "sleep":
        row = db.execute(
            """SELECT e.payload_json,e.payload_hash FROM sleep_reflections r
            JOIN events e ON e.event_id=r.event_id JOIN sleep_runs s ON s.sleep_id=r.sleep_id
            AND s.subject_id=e.subject_id WHERE e.subject_id=? AND s.sleep_id=?
            AND e.event_type='sleep_reflection' AND e.source='subject'
            AND e.payload_archive_key IS NULL
            AND length(CAST(e.payload_json AS BLOB))<=16384""",
            (subject, target),
        ).fetchone()
        data = _payload(row)
        if data.get("model_call_id") == call and data.get("sleep_id") == target:
            return (
                "effect"
                if any(
                    data.get(k)
                    for k in (
                        "facts",
                        "contradictions",
                        "prediction_errors",
                        "unresolved_questions",
                    )
                )
                else "commit_only"
            )
    elif family == "expression":
        row = db.execute(
            """SELECT payload_json,payload_hash FROM events WHERE subject_id=?
            AND event_id=? AND event_type='expression_round_terminal' AND source='subject'
            AND payload_archive_key IS NULL AND length(CAST(payload_json AS BLOB))<=16384""",
            (subject, "evt_expression_done_" + content_hash(call)),
        ).fetchone()
        data = _payload(row)
        if data.get("planner_call_id") == call:
            if data.get("status") in ("rejected", "self_review_declined"):
                return "rejected"
            if data.get("status") == "wait":
                return "commit_only"
            if db.execute(
                "SELECT 1 FROM actions WHERE subject_id=? AND action_id=? AND status='succeeded' "
                "AND tool='autonomous_expression'",
                (subject, data.get("action_id")),
            ).fetchone():
                return "effect"
    # A review sharing an action's purpose is not proof that this call was selected.
    return "unverified"


def output_window(
    db: sqlite3.Connection, subject: str, *, checkpoint: Callable[[], None] | None = None
) -> dict[str, Any]:
    """Last 100 logical calls across all purposes. Include failures in unit cost."""
    groups: dict[str, Counter[str]] = {}
    rejection_ids = set()
    for row in db.execute(
        """SELECT payload_json,payload_hash,event_type FROM events WHERE subject_id=? AND
        ((event_type='cognition_rejected' AND source='cognition_supervisor') OR
        (event_type='research_rejected' AND source='research_supervisor') OR
        (event_type='sleep_reflection_rejected' AND source='reflection_supervisor'))
        AND payload_archive_key IS NULL AND length(CAST(payload_json AS BLOB))<=16384
        ORDER BY rowid DESC LIMIT 100""",
        (subject,),
    ):
        if checkpoint:
            checkpoint()
        kind = {
            "cognition_rejected": "world",
            "research_rejected": "planning",
            "sleep_reflection_rejected": "sleep",
        }[row[2]]
        rejection_ids.add((kind, _payload(row).get("model_call_id")))
    for call in db.execute(
        """SELECT call_id,purpose,status,error_code,NULL AS response_json
        FROM model_calls WHERE subject_id=? ORDER BY rowid DESC LIMIT 100""",
        (subject,),
    ):
        if checkpoint:
            checkpoint()
        cid, purpose, status, error, _ = call
        prefix, _, target = purpose.partition(":")
        family = _FAMILIES.get(prefix, "other")
        group = groups.setdefault(family, Counter())
        group["calls"] += 1
        attempts = db.execute(
            """SELECT attempt_number,status,input_tokens,output_tokens,cost_microusd,
            usage_source,reserved_input_tokens,reserved_output_tokens,reserved_cost_microusd
            FROM model_attempts WHERE subject_id=? AND call_id=?
            ORDER BY attempt_number LIMIT 33""",
            (subject, cid),
        ).fetchall()
        if len(attempts) > 32:
            raise IntegrityError("too many attempts in output sample")
        group["dispatched_calls"] += int(
            any(a[1] not in ("authorized", "cancelled") for a in attempts)
        )
        group.update(CognitiveWorkUsageProjection._usage_for_call(call, attempts))
        group["invalid_structure"] += int(
            status == "failed" and error == "structured_output_invalid"
        )
        group[status] += 1
        if status == "succeeded":
            outcome = _outcome(db, subject, family, target, cid)
            if outcome == "unverified" and (family, cid) in rejection_ids:
                outcome = "rejected"
            group[outcome] += 1
            group["committed"] += int(outcome in ("effect", "commit_only"))
    result = {}
    for name, counts in groups.items():
        complete = not any(
            counts[k]
            for k in (
                "unknown_usage_attempts",
                "unknown_usage_legacy_calls",
                "unsettled_attempts",
                "unknown",
                "prepared",
                "executing",
                "unverified",
                "estimated_usage_tokens",
                "legacy_usage_tokens",
            )
        )
        result[name] = {
            **counts,
            "tokens_per_effect": counts["provider_usage_tokens"] / counts["effect"]
            if complete and counts["effect"]
            else None,
        }
    return result
