"""Bounded, operator-only research traces. Never a source of learning credit."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.goal_evidence import ReviewHistory
from noyra.core.types import content_hash, strict_json_loads
from noyra.world.prediction import PredictionStore

from .metacognition import MetacognitiveControl
from .research import AutonomousResearch
from .work_usage import CognitiveWorkUsageProjection

LIMIT = 8


def _forecasts(c: sqlite3.Connection, subject: str, oid: str) -> tuple[int, int] | None:
    # Only the keyed commit links creation to this observation. A later
    # resolution may cite the same observation without being its forecast.
    event = c.execute(
        "SELECT CASE WHEN length(CAST(payload_json AS BLOB))<=16384 THEN payload_json END,"
        "payload_hash FROM events WHERE subject_id=? AND event_id=? "
        "AND event_type='cognition_committed' AND source='cognition_supervisor'",
        (subject, "evt_world_commit_" + content_hash([subject, oid])),
    ).fetchone()
    if not event or event[0] is None:
        return None
    payload = strict_json_loads(event[0])
    if (
        not isinstance(payload, dict)
        or content_hash(payload) != event[1]
        or payload.get("observation_id") != oid
    ):
        raise IntegrityError("invalid world receipt")
    ids = payload.get("prediction_ids")
    if not isinstance(ids, list) or len(ids) > 16 or len(set(ids)) != len(ids):
        raise IntegrityError("invalid forecast references")
    resolved = 0
    for pid in ids:
        row = c.execute(
            "SELECT * FROM predictions WHERE subject_id=? AND prediction_id=?", (subject, pid)
        ).fetchone()
        if (
            row is None
            or not isinstance(row["idempotency_key"], str)
            or not row["idempotency_key"].startswith(f"world-cognition-prediction:{oid}:")
        ):
            raise IntegrityError("unbound forecast")
        prediction = PredictionStore._from_row(row)
        resolved += int(prediction.status == "resolved")
    return len(ids), resolved


def exploration_trace(
    c: sqlite3.Connection, subject: str, history: ReviewHistory | None, deadline: float
) -> dict[str, Any]:
    """Report only exact decision -> run -> authorized read chains, newest first."""
    rows = c.execute(
        """SELECT * FROM metacognitive_outcomes WHERE subject_id=?
        AND strategy='research' AND source_type='research_run' ORDER BY rowid DESC LIMIT ?""",
        (subject, LIMIT + 1),
    ).fetchall()
    usage = CognitiveWorkUsageProjection(c, subject)
    seen = set()
    traces = []
    material: dict[str, set[str]] = {}
    suggested = set()
    actual = set()
    complete = history is not None and history.complete
    for outcome in rows[:LIMIT]:
        if time.monotonic() >= deadline:
            raise TimeoutError
        decision = c.execute(
            "SELECT * FROM metacognitive_decisions WHERE subject_id=? AND decision_id=? "
            "AND strategy='research' AND target_type='goal'",
            (subject, outcome["decision_id"]),
        ).fetchone()
        if decision is None or outcome["state_hash"] != MetacognitiveControl._outcome_hash(
            *(
                outcome[k]
                for k in (
                    "decision_id",
                    "strategy",
                    "source_type",
                    "source_id",
                    "outcome",
                    "token_cost",
                    "rationale_code",
                    "created_at",
                )
            )
        ):
            raise IntegrityError("unverified research decision")
        target = MetacognitiveControl._decision_from_row(decision).target_id
        row = c.execute(
            """SELECT * FROM research_search_runs WHERE subject_id=? AND research_id=?
          AND project_id IS NULL AND phase_id IS NULL
          AND length(CAST(rounds_json AS BLOB))<=262144
          AND length(CAST(plan_json AS BLOB))<=65536
          AND length(CAST(accepted_source_ids_json AS BLOB))<=16384""",
            (subject, outcome["source_id"]),
        ).fetchone()
        if row is None or row["research_id"] in seen:
            raise IntegrityError("ambiguous research trace")
        seen.add(row["research_id"])
        readings = AutonomousResearch.verified_readings(c, subject, row)
        work = usage.for_decision(outcome["decision_id"])
        if not work or work.get("research_id") != row["research_id"]:
            raise IntegrityError("unbound usage")
        goal = row["goal_id"]
        if row["status"] != "waited" and goal:
            suggested.add(target)
            actual.add(goal)
        contents = set()
        analyzed = support = counter = clean = forecasts = resolved = missing = 0
        for read in readings or []:
            if time.monotonic() >= deadline:
                raise TimeoutError
            oid = read["observation_id"]
            obs = c.execute(
                "SELECT status,injection_signals_json FROM observations "
                "WHERE subject_id=? AND observation_id=?",
                (subject, oid),
            ).fetchone()
            if obs["injection_signals_json"] != "[]":
                continue
            clean += 1
            contents.add(read["content_hash"])
            if obs["status"] != "analyzed":
                continue
            analyzed += 1
            if history is not None and complete:
                support += int(oid in history.support)
                counter += int(oid in history.counter)
            linked = _forecasts(c, subject, oid)
            if linked is None:
                missing += 1
            else:
                forecasts += linked[0]
                resolved += linked[1]
        repeated = None
        if readings is not None and goal:
            # A repeated digest is not independent corroboration. Compare only
            # runs for the same actual goal, with no claim about all history.
            newer = material.setdefault(goal, set())
            repeated = len(contents & newer)
            newer.update(contents)
        traces.append(
            {
                "suggested": content_hash([subject, target])[:10],
                "actual": content_hash([subject, goal])[:10] if goal else None,
                "benefit": work["research_benefit"],
                "verified": readings is not None,
                "reads": len(readings or []),
                "clean": clean,
                "distinct": len(contents),
                "also_in_newer_runs": repeated,
                "analyzed": analyzed,
                "support": support if complete else None,
                "counter": counter if complete else None,
                "forecasts": forecasts,
                "resolved": resolved,
                "missing_receipts": missing,
                "tokens": str(work["known_total_tokens"]),
                "usage_complete": work["usage_complete"],
                "unsettled": work["unsettled_attempts"],
            }
        )
    if time.monotonic() >= deadline:
        raise TimeoutError
    return {
        "status": "ok",
        "limit": LIMIT,
        "truncated": len(rows) > LIMIT,
        "suggested_only": len(suggested - actual),
        "runs": traces,
    }
