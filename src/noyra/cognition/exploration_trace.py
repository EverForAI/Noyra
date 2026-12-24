"""Bounded, operator-only research traces. Never a source of learning credit."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from datetime import datetime
from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.goal_evidence import ReviewHistory
from noyra.core.types import content_hash, strict_json_loads
from noyra.learning.outcomes import OutcomeEvaluator
from noyra.world.prediction import PredictionStore

from .discovery import host_key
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


def _verified_run(
    c: sqlite3.Connection, subject: str, outcome: sqlite3.Row, seen: set[str]
) -> tuple[str, sqlite3.Row, list[dict[str, Any]] | None]:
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
    if not isinstance(target, str) or not target:
        raise IntegrityError("missing suggested goal")
    return target, row, readings


TREND_LIMIT = 32


def research_trend(c: sqlite3.Connection, subject: str, deadline: float) -> dict[str, Any]:
    """Separate, optional longer sample. Never count waits as goal choices."""
    rows = c.execute(
        """SELECT * FROM metacognitive_outcomes WHERE subject_id=?
        AND strategy='research' AND source_type='research_run' ORDER BY rowid DESC LIMIT ?""",
        (subject, TREND_LIMIT + 1),
    ).fetchall()
    seen: set[str] = set()
    choices: Counter[str] = Counter()
    suggested: Counter[str] = Counter()
    contents: set[str] = set()
    pending: list[datetime] = []
    stamps: list[datetime] = []
    hosts: Counter[str] = Counter()
    productive = 0
    waiting = unverified = clean = unprocessed = 0
    for outcome in rows[:TREND_LIMIT]:
        if time.monotonic() >= deadline:
            raise TimeoutError
        target, row, readings = _verified_run(c, subject, outcome, seen)
        stamp = AutonomousResearch._parse_time(row["created_at"])
        stamps.append(stamp)
        if row["status"] == "waited":
            waiting += 1
            continue
        goal = row["goal_id"]
        if goal:
            choices[goal] += 1
            suggested[target] += 1
            if row["status"] in {"accepted", "no_results", "failed"}:
                ev = c.execute(
                    "SELECT * FROM outcome_evaluations WHERE subject_id=? "
                    "AND source_type='research' AND source_id=?",
                    (subject, row["research_id"]),
                ).fetchone()
                if ev is None:
                    pending.append(stamp)
                else:
                    if ev["goal_id"] != goal or ev["source_status"] != row["status"]:
                        raise IntegrityError("unbound research evaluation")
                    OutcomeEvaluator._evaluation_from_row(ev)
        if readings is None:
            unverified += 1
        before = clean
        for read in readings or []:
            obs = c.execute(
                "SELECT status,injection_signals_json,canonical_url FROM observations "
                "WHERE subject_id=? AND observation_id=?",
                (subject, read["observation_id"]),
            ).fetchone()
            if obs is None:
                raise IntegrityError("missing research observation")
            if obs["injection_signals_json"] == "[]":
                clean += 1
                contents.add(read["content_hash"])
                unprocessed += int(obs["status"] == "new")
                hosts[host_key(obs["canonical_url"])] += 1
        productive += int(clean > before)
    if time.monotonic() >= deadline:
        raise TimeoutError
    return {
        "status": "ok",
        "limit": TREND_LIMIT,
        "runs": len(stamps),
        "truncated": len(rows) > TREND_LIMIT,
        "since": min(stamps).isoformat() if stamps else None,
        "until": max(stamps).isoformat() if stamps else None,
        "waiting": waiting,
        "unverified": unverified,
        "clean": clean,
        "hosts": len(hosts),
        "largest_host": max(hosts.values(), default=0),
        "productive": productive,
        "distinct": len(contents),
        "unprocessed": unprocessed,
        "pending": len(pending),
        "oldest_pending_at": min(pending).isoformat() if pending else None,
        "coverage": [
            {
                "reference": content_hash([subject, g])[:10],
                "suggested": suggested[g],
                "selected": choices[g],
            }
            for g in dict.fromkeys([*suggested, *choices])
        ],
    }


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
    seen: set[str] = set()
    traces = []
    material: dict[str, set[str]] = {}
    suggested: Counter[str] = Counter()
    actual: Counter[str] = Counter()
    pending: list[datetime] = []
    waiting = 0
    by_goal: dict[str, set[str]] = {}
    incomplete: set[str] = set()
    hosts: Counter[str] = Counter()
    productive = 0
    analyzed_material: set[str] = set()
    all_material: set[str] = set()
    complete = history is not None and history.complete
    for outcome in rows[:LIMIT]:
        if time.monotonic() >= deadline:
            raise TimeoutError
        target, row, readings = _verified_run(c, subject, outcome, seen)
        work = usage.for_decision(outcome["decision_id"])
        if not work or work.get("research_id") != row["research_id"]:
            raise IntegrityError("unbound usage")
        goal = row["goal_id"]
        if row["status"] == "waited":
            waiting += 1
        elif goal:
            suggested[target] += 1
            actual[goal] += 1
        if work["research_benefit"] == "pending_evaluation":
            pending.append(AutonomousResearch._parse_time(row["created_at"]))
        contents = set()
        analyzed = support = counter = clean = forecasts = resolved = missing = 0
        for read in readings or []:
            if time.monotonic() >= deadline:
                raise TimeoutError
            oid = read["observation_id"]
            obs = c.execute(
                "SELECT status,injection_signals_json,canonical_url FROM observations "
                "WHERE subject_id=? AND observation_id=?",
                (subject, oid),
            ).fetchone()
            if obs is None:
                raise IntegrityError("missing research observation")
            if obs["injection_signals_json"] != "[]":
                continue
            clean += 1
            contents.add(read["content_hash"])
            hosts[host_key(obs["canonical_url"])] += 1
            all_material.add(read["content_hash"])
            if obs["status"] != "analyzed":
                continue
            analyzed += 1
            analyzed_material.add(read["content_hash"])
            if history is not None and complete:
                support += int(oid in history.support)
                counter += int(oid in history.counter)
            linked = _forecasts(c, subject, oid)
            if linked is None:
                missing += 1
            else:
                forecasts += linked[0]
                resolved += linked[1]
        productive += int(bool(clean) and row["status"] != "waited")
        repeated = None
        if readings is None and goal:
            incomplete.add(goal)
        if readings is not None and goal:
            # A repeated digest is not independent corroboration. Compare only
            # runs for the same actual goal, with no claim about all history.
            if row["status"] != "waited":
                by_goal.setdefault(goal, set()).update(contents)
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
                "usage": {
                    "planner_tokens": str(work["planner_known_tokens"]),
                    "auxiliary_tokens": str(work["auxiliary_known_tokens"]),
                    "reserved_tokens": str(work["unsettled_reserved_tokens"]),
                    "provider_microusd": str(work["known_provider_cost_microusd"]),
                    "estimated_microusd": str(work["known_estimated_cost_microusd"]),
                    "legacy_microusd": str(work["known_legacy_cost_microusd"]),
                    "reserved_microusd": str(work["unsettled_reserved_cost_microusd"]),
                    "cost_complete": work["cost_complete"],
                    "external_actions": work["external_search_actions"],
                    "partial": work["attribution_status"] != "exact_linkage",
                },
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
        "suggested_only": len(suggested.keys() - actual.keys()),
        # Only compare identities inside this bounded window. Never credit
        # a suggestion, a repeated digest or a settled forecast as progress.
        "window": {
            "waiting": waiting,
            "pending": len(pending),
            "oldest_pending_at": min(pending).isoformat() if pending else None,
            "distinct": len(all_material),
            "analyzed_distinct": len(analyzed_material),
            "hosts": len(hosts),
            "largest_host": max(hosts.values(), default=0),
            "productive": productive,
            "tokens_per_analyzed": str(
                sum(int(t["tokens"]) for t in traces) // len(analyzed_material)
            )
            if analyzed_material and all(t["verified"] and t["usage_complete"] for t in traces)
            else None,
            "coverage": [
                {
                    "reference": content_hash([subject, g])[:10],
                    "suggested": suggested[g],
                    "selected": actual[g],
                    "distinct": len(by_goal.get(g, set()))
                    if actual[g] and g not in incomplete
                    else None,
                }
                for g in dict.fromkeys([*suggested, *actual])
            ],
        },
        "runs": traces,
    }


def inquiry_quality(c: sqlite3.Connection, subject: str, deadline: float) -> dict[str, Any]:
    """Count recent private inquiries without exporting their identifiers or contents."""
    from . import inquiry, research_topics
    from .thought import IntrinsicThought

    if time.monotonic() >= deadline:
        raise TimeoutError
    rows = c.execute(
        "SELECT * FROM thought_agenda_items WHERE subject_id=? AND source_type='question' "
        "AND source_id GLOB ? ORDER BY rowid DESC LIMIT ?",
        (subject, research_topics.PREFIX + "*", LIMIT + 1),
    ).fetchall()
    goals = reviewed = reviews = counter = overlap = changes = withdrawals = 0
    for row in rows[:LIMIT]:
        if time.monotonic() >= deadline:
            raise TimeoutError
        item = IntrinsicThought._agenda_from_row(row)
        goal = c.execute(
            "SELECT t.* FROM thought_episodes t WHERE t.subject_id=? AND t.agenda_id=? "
            "AND t.created_goal_id IS NOT NULL ORDER BY t.rowid LIMIT 1",
            (subject, item.agenda_id),
        ).fetchone()
        if goal:
            episode = IntrinsicThought._episode_from_row(goal)
            if not c.execute(
                "SELECT 1 FROM goals WHERE subject_id=? AND goal_id=? AND origin='self'",
                (subject, episode.created_goal_id),
            ).fetchone():
                raise IntegrityError("missing inquiry goal")
            goals += 1
        records = inquiry.history(c, subject, item.agenda_id)
        reviewed += bool(records)
        reviews += len(records)
        prior = None
        for record in records:
            overlap += record["shared_origin_signal"] or record["repeated_origin_signal"]
            counter += any(
                e["relation"] == "counter" for h in record["hypotheses"] for e in h["evidence"]
            )
            states = record["states"]
            changes += prior is not None and prior != states
            withdrawals += any(
                v == "withdrawn" and (not prior or prior[k] != "withdrawn")
                for k, v in states.items()
            )
            prior = states
    if time.monotonic() >= deadline:
        raise TimeoutError
    return dict(
        status="ok",
        limit=LIMIT,
        questions=min(len(rows), LIMIT),
        truncated=len(rows) > LIMIT,
        with_goal=goals,
        reviewed=reviewed,
        reviews=reviews,
        counter=counter,
        overlap=overlap,
        changes=changes,
        withdrawals=withdrawals,
    )
