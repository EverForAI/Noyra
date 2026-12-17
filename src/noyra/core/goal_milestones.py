"""Reversible, read-only evaluation of the recorded project contract for a goal.

A project is a proxy, not a definition of the entire goal. No language inference,
file access or new ledger entries. Recompute from the caller's snapshot, including
negative evidence, instead of accumulating credits across observations.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Set
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .goal_evidence import instant
from .types import content_hash, strict_json_loads


@dataclass(frozen=True)
class PhaseReceipt:
    project: str
    evidence: dict[str, Any]
    checks: frozenset[str]
    research_id: str | None
    call_id: str | None
    result_hash: str


# Each kind requires the appropriate executable checks, in addition to the
# common receipt digest and phase checks already required by goal_shadow.
_RULES = {
    "research_note": ("exploration", {"research_state", "research_sources", "research_model_call"}),
    "knowledge_collection": (
        "knowledge",
        {"research_state", "research_sources", "research_model_call"},
    ),
    "prediction_record": (
        "prediction",
        {"prediction_state", "prediction_review", "prediction_observations"},
    ),
    "software_prototype": (
        "delivery",
        {
            "prototype_build",
            "prototype_tests",
            "software_model_call",
            "atomic_publication",
            "handle_relative_paths",
        },
    ),
    "self_experiment": (
        "experiment",
        {"self_experiment_baseline", "self_experiment_follow_up", "self_experiment_delta"},
    ),
    "collaboration_request": (
        "request",
        {"collaboration_state", "collaboration_content", "collaboration_delivery_intent"},
    ),
}


def _strings(items: Any, limit: int) -> list[str]:
    if (
        not isinstance(items, list)
        or not 1 <= len(items) <= limit
        or not all(isinstance(v, str) and v.strip() and len(v) <= 1000 for v in items)
        or len(set(items)) != len(items)
    ):
        raise ValueError("invalid milestone references")
    return items


def _forecast(
    c: sqlite3.Connection, subject: str, phase: sqlite3.Row, proof: PhaseReceipt
) -> set[str]:
    data = proof.evidence
    forecast = c.execute(
        """SELECT probability, outcome, brier_score, resolved_at, target_at, resolution_criteria
        FROM predictions WHERE subject_id=? AND prediction_id=? AND idempotency_key=?
        AND status='resolved'""",
        (subject, data["prediction_id"], f"project-prediction:{proof.project}:{phase['phase_id']}"),
    ).fetchone()
    if (
        forecast is None
        or type(data["outcome"]) is not bool
        or forecast["outcome"] != int(data["outcome"])
        or not forecast["resolved_at"]
        or forecast["resolution_criteria"]
        != "; ".join(strict_json_loads(phase["acceptance_criteria_json"]))
        or any(
            forecast[k] != data[k]
            for k in ("probability", "brier_score", "target_at", "resolved_at")
        )
        or not 0 <= forecast["probability"] <= 1
        or abs((forecast["probability"] - forecast["outcome"]) ** 2 - forecast["brier_score"])
        > 1e-12
    ):
        raise ValueError("unbound resolution")
    # Resolving false is a measured forecast, not a successful prediction.
    return set(_strings(data["evidence_observation_ids"], 64)) | set(
        _strings(data["resolution_evidence_observation_ids"], 64)
    )


def _readings(
    c: sqlite3.Connection, subject: str, goal: str, phase: sqlite3.Row, proof: PhaseReceipt
) -> dict[str, tuple[str, str]]:
    data = proof.evidence
    row = c.execute(
        """SELECT accepted_source_ids_json, result_count, rounds_json
        FROM research_search_runs WHERE subject_id=? AND goal_id=? AND project_id=?
        AND phase_id=? AND research_id=? AND planner_call_id=? AND status='accepted'
        AND length(CAST(rounds_json AS BLOB))<=65536
        AND length(CAST(accepted_source_ids_json AS BLOB))<=4096""",
        (subject, goal, proof.project, phase["phase_id"], proof.research_id, proof.call_id),
    ).fetchone()
    if (
        row is None
        or data["research_id"] != proof.research_id
        or data["status"] != "accepted"
        or data["result_count"] != row["result_count"]
        or row["result_count"] < 1
        or data["accepted_source_ids"] != strict_json_loads(row["accepted_source_ids_json"])
    ):
        raise ValueError("unbound research")
    accepted = set(_strings(data["accepted_source_ids"], 12))
    rounds = strict_json_loads(row["rounds_json"])
    if not isinstance(rounds, list) or not rounds or not isinstance(rounds[-1], dict):
        raise ValueError("missing reading round")
    if any(not isinstance(r, dict) or "reading_format" in r for r in rounds[:-1]):
        raise ValueError("ambiguous reading round")
    readings = rounds[-1].get("readings")
    if (
        rounds[-1].get("reading_format") != "noyra-research-reading/v1"
        or not isinstance(readings, list)
        or len(readings) > 12
    ):
        raise ValueError("candidate discovery alone is not reading evidence")
    expected: dict[str, tuple[str, str]] = {}
    actions: dict[str, str] = {}
    for item in readings:
        if (
            not isinstance(item, dict)
            or set(item) != {"action_id", "observation_id", "source_id", "content_hash"}
            or not all(isinstance(v, str) and v for v in item.values())
        ):
            raise ValueError("invalid reading reference")
        if item["source_id"] in accepted:
            if item["observation_id"] in expected or item["action_id"] in actions:
                raise ValueError("duplicate reading reference")
            actions[item["action_id"]] = item["observation_id"]
            expected[item["observation_id"]] = (item["source_id"], item["content_hash"])
    if {s for s, _ in expected.values()} != accepted:
        raise ValueError("missing reading evidence")
    # Bind each reading to the actual action, not just the same source or URL.
    slots = ",".join("?" for _ in actions)
    calls = c.execute(
        f"""SELECT action_id,result_json FROM actions
        WHERE subject_id=? AND goal_id=? AND project_id=? AND phase_id=?
        AND action_id IN ({slots}) AND status='succeeded' AND action_type='web_read'
        AND tool='safe_web_reader' AND length(CAST(result_json AS BLOB))<=65536""",
        (subject, goal, proof.project, phase["phase_id"], *actions),
    ).fetchall()
    if len(calls) != len(actions):
        raise ValueError("missing reading actions")
    for call in calls:
        oid = actions[call["action_id"]]
        result = strict_json_loads(call["result_json"])
        if (
            not isinstance(result, dict)
            or result.get("observation_id") != oid
            or result.get("observation_created") is not True
            or (result.get("source_id"), result.get("observation_hash")) != expected[oid]
        ):
            raise ValueError("unbound reading action")
    return expected


def _evaluate(
    c: sqlite3.Connection,
    subject: str,
    goal: str,
    phase: sqlite3.Row,
    proof: PhaseReceipt,
    support: Set[str],
    counter: Set[str],
    truncated: bool,
    credited: set[str],
    research: dict[str, Any],
) -> str:
    kind = phase["output_type"]
    rule, required = _RULES[kind]
    if not required.issubset(proof.checks):
        return "invalidated"
    if rule == "request":
        # Sending is not proof that anyone fulfilled the request.
        return "intent_only"
    if rule == "experiment":
        # A measured change has no direction of improvement without a target.
        return "measurement_only"
    if rule == "delivery":
        data = proof.evidence
        if not all(
            isinstance(data[k], dict)
            and data[k].get("status") == "passed"
            and isinstance(data[k].get("checks"), list)
            and data[k]["checks"]
            for k in ("build", "tests")
        ):
            return "invalidated"
        call = c.execute(
            """SELECT 1 FROM model_calls WHERE subject_id=? AND call_id=?
            AND status='succeeded' AND purpose=?""",
            (
                subject,
                proof.call_id,
                f"autonomous_project_software:{proof.project}:{phase['phase_id']}",
            ),
        ).fetchone()
        if (
            not call
            or data["tests"].get("format") != "noyra-prototype-tests/v1"
            or type(data["tests"].get("test_count")) is not int
            or data["tests"]["test_count"] != len(data["tests"]["checks"])
        ):
            return "invalidated"
        return "supported"
    expected: dict[str, tuple[str, str]] = {}
    if rule == "prediction":
        ids = _forecast(c, subject, phase, proof)
    else:
        expected = _readings(c, subject, goal, phase, proof)
        ids = set(expected)
    placeholders = ",".join("?" for _ in ids)
    rows = c.execute(
        f"""SELECT o.observation_id,o.source_id,o.content_hash FROM observations o
        JOIN world_sources s ON s.source_id=o.source_id AND s.subject_id=o.subject_id
        WHERE o.subject_id=? AND o.observation_id IN ({placeholders}) AND o.status='analyzed'
        AND o.injection_signals_json='[]' AND s.status!='blocked'""",
        (subject, *ids),
    ).fetchall()
    if len(rows) != len(ids) or any(
        not isinstance(r["content_hash"], str)
        or len(r["content_hash"]) != 64
        or (expected and expected.get(r["observation_id"]) != (r["source_id"], r["content_hash"]))
        for r in rows
    ):
        return "invalidated"
    if expected:
        # Only publish aggregate links after checking every action and observation.
        # Citations may overlap and cannot prove a belief or goal revision.
        research.update(
            reads=len(ids),
            sources=len({r["source_id"] for r in rows}),
            distinct=len({r["content_hash"] for r in rows}),
            repeated=len({r["content_hash"] for r in rows} & credited),
            support=None if truncated else len(ids & support),
            counter=None if truncated else len(ids & counter),
        )
    if any(oid in counter for oid in ids):
        return "counterevidence"
    # A prior objection can age out of the window. Silence must never restore credit.
    if truncated:
        return "incomplete_history"
    if rule == "prediction":
        return "supported" if proof.evidence["outcome"] else "forecast_false"
    distinct = {
        r["content_hash"] for r in rows if rule == "exploration" or r["observation_id"] in support
    }
    if not distinct:
        return "unconfirmed"
    if not distinct - credited:
        return "duplicate"
    credited.update(distinct)
    return "supported"


def _project(c: sqlite3.Connection, subject: str, goal: str) -> sqlite3.Row | None:
    # Prefer the unique live project. Do not mix criteria or receipts across projects.
    project: sqlite3.Row | None = c.execute(
        """SELECT project_id,status,created_at,
            CASE WHEN length(CAST(acceptance_criteria_json AS BLOB))<=65536
            THEN acceptance_criteria_json END AS acceptance_criteria_json FROM autonomous_projects
        WHERE subject_id=? AND goal_id=? AND status IN ('planned','active','paused','blocked')
        LIMIT 1""",
        (subject, goal),
    ).fetchone()
    if project is not None:
        return project
    # Limit *before* filtering by goal so that the status/time index bounds history.
    project = c.execute(
        """SELECT project_id,status,created_at,
             CASE WHEN length(CAST(acceptance_criteria_json AS BLOB))<=65536
             THEN acceptance_criteria_json END AS acceptance_criteria_json
        FROM autonomous_projects WHERE subject_id=? AND goal_id=? AND project_id=(
        SELECT project_id FROM (
        SELECT * FROM (SELECT project_id,goal_id,status,updated_at
            FROM autonomous_projects WHERE subject_id=? AND status='completed'
            ORDER BY updated_at DESC,rowid LIMIT 32)
        UNION ALL
        SELECT * FROM (SELECT project_id,goal_id,status,updated_at
            FROM autonomous_projects WHERE subject_id=? AND status='abandoned'
            ORDER BY updated_at DESC,rowid LIMIT 32)
        ) WHERE goal_id=? ORDER BY updated_at DESC,status,project_id LIMIT 1)""",
        (subject, goal, subject, subject, goal),
    ).fetchone()
    return project


def assess_contract(
    c: sqlite3.Connection,
    subject: str,
    goal: str,
    receipts: dict[str, PhaseReceipt],
    support: Set[str],
    counter: Set[str],
    *,
    reviews_truncated: bool,
    definition_since: datetime | None = None,
    deadline: float,
) -> dict[str, Any]:
    """Reconcile past receipts with current support. Emit only counts, codes and opaque labels."""
    project = _project(c, subject, goal)
    if project is None:
        return {"status": "no_sampled_contract"}
    if definition_since is not None and instant(project["created_at"]) <= definition_since:
        return {"status": "prior_version"}
    project_id = project["project_id"]
    criteria = _strings(strict_json_loads(project["acceptance_criteria_json"]), 8)
    phases = c.execute(
        """SELECT phase_id,phase_key,position,status,output_type,
            CASE WHEN length(CAST(acceptance_criteria_json AS BLOB))<=65536
            THEN acceptance_criteria_json END AS acceptance_criteria_json,
            CASE WHEN length(CAST(dependency_keys_json AS BLOB))<=8192
            THEN dependency_keys_json END AS dependency_keys_json
        FROM autonomous_project_phases WHERE project_id=? AND subject_id=?
        ORDER BY position LIMIT 9""",
        (project_id, subject),
    ).fetchall()
    if not 2 <= len(phases) <= 8:
        raise ValueError("invalid phase count")
    seen: set[str] = set()
    valid: set[str] = set()
    contents: set[str] = set()
    history = []
    for position, phase in enumerate(phases, 1):
        if time.monotonic() >= deadline:
            raise TimeoutError
        key = phase["phase_key"]
        dependencies = strict_json_loads(phase["dependency_keys_json"])
        required = set(_strings(dependencies, 8)) if dependencies != [] else set()
        rules = _strings(strict_json_loads(phase["acceptance_criteria_json"]), 8)
        if position != phase["position"] or not key or key in seen or not required <= seen:
            raise ValueError("invalid phase order")
        seen.add(key)
        proof = receipts.get(phase["phase_id"])
        research: dict[str, Any] = {}
        state = "pending"
        if phase["status"] == "completed":
            if not proof or proof.project != project_id:
                state = "missing_receipt"
            elif not required <= valid:
                state = "dependency_held"
            else:
                try:
                    state = _evaluate(
                        c,
                        subject,
                        goal,
                        phase,
                        proof,
                        support,
                        counter,
                        reviews_truncated,
                        contents,
                        research,
                    )
                except (
                    ValueError,
                    KeyError,
                    TypeError,
                    OverflowError,
                    IndexError,
                    sqlite3.ProgrammingError,
                ):
                    state = "invalidated"
        if state == "supported":
            valid.add(key)
        history.append(
            {
                "position": position,
                "research": research or None,
                "kind": _RULES[phase["output_type"]][0],
                "criteria": len(rules),
                "state": state,
                "completed": phase["status"] == "completed",
                "reference": content_hash(
                    [subject, goal, project_id, key, phase["output_type"], dependencies, rules]
                )[:12],
                "receipt": proof.result_hash[:12] if proof else None,
            }
        )
    held = sum(item["completed"] and item["state"] != "supported" for item in history)
    if project["status"] == "completed" and any(not m["completed"] for m in history):
        raise ValueError("completed project missing phase completion")
    if project["status"] == "abandoned":
        # Keep the historical receipts visible without crediting a retired contract.
        for item in history:
            if item["state"] == "supported":
                item["state"] = "retired"
        held += len(valid)
        valid.clear()
        status = "abandoned"
    elif held:
        status = "review_required"
    elif project["status"] == "completed" and len(valid) == len(phases):
        status = "project_supported"
    elif project["status"] in {"paused", "blocked", "planned"}:
        status = project["status"]
    else:
        status = "in_progress"
    return {
        "status": status,
        "criteria": len(criteria),
        "supported": len(valid),
        "held": held,
        "reference": content_hash(
            [subject, goal, project_id, criteria, [m["reference"] for m in history]]
        )[:12],
        "milestones": history,
    }
