"""Operator-only shadow sample. Never a goal revision, ranking or learning input."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from .goal_milestones import PhaseReceipt, assess_contract
from .types import canonical_json, content_hash, strict_finite_float, strict_json_loads

GOALS = 6
WINDOW = 32
FORECASTS = 64
# Limit JSON before materializing it in Python; no observation bodies, model
# responses, workspace files or archived payloads are opened by this reader.
_MAX_BYTES = 65536


def _probability(value: object) -> float:
    result = strict_finite_float(value)
    if not 0 <= result <= 1:
        raise ValueError("invalid metric")
    return result


def _checkpoint(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError


def _reviews(
    c: sqlite3.Connection, subject: str, deadline: float
) -> tuple[set[str], set[str], bool]:
    rows = c.execute(
        """SELECT status, proposal_hash, model_call_id, trigger_observation_id, state_hash,
                  CASE WHEN length(CAST(applied_belief_ids_json AS BLOB)) <= 4096
                       THEN applied_belief_ids_json END AS applied_belief_ids_json,
                  CASE WHEN length(CAST(resolved_prediction_ids_json AS BLOB)) <= 4096
                       THEN resolved_prediction_ids_json END AS resolved_prediction_ids_json,
                  CASE WHEN length(CAST(summary AS BLOB)) <= 80000 THEN summary END AS summary,
                  CASE WHEN length(CAST(proposal_json AS BLOB)) <= ? THEN proposal_json END AS body
           FROM epistemic_review_runs WHERE subject_id=?
           ORDER BY created_at DESC, review_id DESC LIMIT ?""",
        (_MAX_BYTES, subject, WINDOW + 1),
    ).fetchall()
    support: set[str] = set()
    counter: set[str] = set()
    for row in rows[:WINDOW]:
        _checkpoint(deadline)
        if row["status"] != "committed":
            continue
        proposal = strict_json_loads(row["body"])
        if not isinstance(proposal, dict) or content_hash(proposal) != row["proposal_hash"]:
            raise ValueError("invalid proposal")
        changes = proposal["belief_revisions"]
        if (
            not isinstance(changes, list)
            or len(changes) > 8
            or not all(isinstance(r, dict) for r in changes)
        ):
            raise ValueError("invalid revisions")
        beliefs = [r["belief_id"] for r in changes]
        if not all(isinstance(i, str) and i for i in beliefs) or len(set(beliefs)) != len(beliefs):
            raise ValueError("invalid belief ids")
        state = {
            "model_call_id": row["model_call_id"],
            "status": row["status"],
            "trigger_observation_id": row["trigger_observation_id"],
            "belief_ids": beliefs,
            "prediction_ids": strict_json_loads(row["resolved_prediction_ids_json"]),
            "summary": row["summary"],
        }
        if (
            content_hash(state) != row["state_hash"]
            or canonical_json(beliefs) != row["applied_belief_ids_json"]
        ):
            raise ValueError("unapplied revisions")
        for change in changes:
            for field, target in (
                ("supporting_observation_ids", support),
                ("counter_observation_ids", counter),
            ):
                ids = change[field]
                if (
                    not isinstance(ids, list)
                    or len(ids) > 16
                    or not all(isinstance(i, str) and i for i in ids)
                ):
                    raise ValueError("invalid references")
                target.update(ids)
    return support, counter, len(rows) > WINDOW


def _milestones(
    c: sqlite3.Connection, subject: str, goals: set[str], deadline: float
) -> tuple[dict[str, dict[str, PhaseReceipt]], bool]:
    # Sample successes BEFORE joining. Completion increments the phase attempt;
    # an old attempt or an execution still awaiting review is not acceptance.
    rows = c.execute(
        """SELECT e.*, p.goal_id, ph.status AS phase_status, ph.attempt_count,
                  ph.output_type, CASE WHEN length(CAST(ph.acceptance_criteria_json AS BLOB)) <= ?
                      THEN ph.acceptance_criteria_json END AS acceptance_criteria_json
           FROM (SELECT execution_id, subject_id, project_id, phase_id, execution_key,
                        execution_type, workflow, status, research_id, action_id, model_call_id,
                        artifact_path, artifact_hash, result_hash, error_code, created_at,
                        updated_at, completed_at,
                        CASE WHEN length(CAST(acceptance_json AS BLOB)) <= ?
                             THEN acceptance_json END AS body
                 FROM autonomous_project_executions WHERE subject_id=? AND status='succeeded'
                 ORDER BY updated_at DESC, rowid LIMIT ?) e
           LEFT JOIN autonomous_projects p ON p.project_id=e.project_id
                AND p.subject_id=e.subject_id
           LEFT JOIN autonomous_project_phases ph ON ph.phase_id=e.phase_id
                AND ph.project_id=e.project_id AND ph.subject_id=e.subject_id""",
        (_MAX_BYTES, _MAX_BYTES, subject, WINDOW + 1),
    ).fetchall()
    accepted: dict[str, dict[str, PhaseReceipt]] = {g: {} for g in goals}
    for row in rows[:WINDOW]:
        _checkpoint(deadline)
        if row["goal_id"] not in goals or row["phase_status"] != "completed":
            continue
        key = f"{row['project_id']}:{row['phase_id']}:{row['attempt_count'] - 1}"
        if row["execution_key"] != key:
            continue
        receipt = strict_json_loads(row["body"])
        if (
            not isinstance(receipt, dict)
            or receipt.get("contract_version") != "project-execution/v2"
        ):
            raise ValueError("unsupported phase receipt")
        evidence = receipt["evidence"]
        digest = content_hash(evidence)
        validator = receipt["validator"]
        criteria = receipt["phase_criteria"]
        # Check the stored validation receipt, not the present-day artifact.
        payload = {
            k: row[k]
            for k in (
                "execution_id",
                "subject_id",
                "project_id",
                "phase_id",
                "execution_key",
                "execution_type",
                "workflow",
                "status",
                "research_id",
                "action_id",
                "model_call_id",
                "artifact_path",
                "artifact_hash",
                "error_code",
                "created_at",
                "updated_at",
                "completed_at",
            )
        }
        if (
            not isinstance(evidence, dict)
            or not evidence
            or not isinstance(validator, dict)
            or not isinstance(criteria, list)
            or not criteria
            or canonical_json(criteria) != row["acceptance_criteria_json"]
            or row["execution_type"] != row["output_type"]
            or validator["name"] != row["output_type"]
            or validator["status"] != "passed"
            or type(validator["version"]) is not int
            or validator["version"] != 1
            or not isinstance(validator["checks"], list)
            or not {"artifact_bytes", "evidence_digest", "phase_binding"}.issubset(
                validator["checks"]
            )
            or not row["completed_at"]
            or validator["validated_at"] != row["completed_at"]
            or not (
                digest
                == receipt["evidence_hash"]
                == validator["evidence_hash"]
                == validator["artifact_hash"]
                == row["artifact_hash"]
            )
            or content_hash({**payload, "acceptance": receipt}) != row["result_hash"]
        ):
            raise ValueError("invalid phase receipt")
        accepted[row["goal_id"]][row["phase_id"]] = PhaseReceipt(
            row["project_id"],
            evidence,
            frozenset(validator["checks"]),
            row["research_id"],
            row["model_call_id"],
            row["result_hash"],
        )
    return accepted, len(rows) > WINDOW


def _calibration(c: sqlite3.Connection, subject: str) -> dict[str, Any]:
    # Predictions have no general goal foreign key. Never assign a subject's
    # forecast performance to a goal merely because it shared an observation.
    rows = c.execute(
        """SELECT probability,outcome,brier_score,resolved_at FROM predictions
           WHERE subject_id=? AND status='resolved' ORDER BY target_at DESC, rowid DESC LIMIT ?""",
        (subject, FORECASTS + 1),
    ).fetchall()
    scores = []
    bias = []
    for row in rows[:FORECASTS]:
        probability = _probability(row["probability"])
        outcome = row["outcome"]
        # Match PredictionStore's durable lifecycle and rounding tolerance.
        score = _probability(row["brier_score"])
        if (
            not row["resolved_at"]
            or outcome not in (0, 1)
            or abs(score - (probability - outcome) ** 2) > 1e-12
        ):
            raise ValueError("invalid prediction score")
        scores.append(score)
        bias.append(probability - outcome)
    return {
        "resolved": len(scores),
        "truncated": len(rows) > FORECASTS,
        "mean_brier": round(sum(scores) / len(scores), 6) if scores else None,
        "mean_bias": round(sum(bias) / len(bias), 6) if bias else None,
    }


def _goal(
    c: sqlite3.Connection,
    subject: str,
    goal: sqlite3.Row,
    support: set[str],
    counter: set[str],
    milestones: int,
) -> dict[str, Any]:
    rows = c.execute(
        """SELECT e.outcome,e.source_type,e.source_status,e.progress_before,e.progress_after,
                  o.observation_id,o.content_hash,o.source_id, r.research_id
           FROM outcome_evaluations e
           LEFT JOIN action_deliberation_runs d ON e.source_type='action'
                AND d.deliberation_id=e.source_id AND d.subject_id=e.subject_id
                AND d.goal_id=e.goal_id AND d.observation_id=e.observation_id
                AND d.status='succeeded'
           LEFT JOIN observations o ON o.observation_id=d.observation_id
                AND o.subject_id=e.subject_id
                AND o.source_id=d.source_id AND o.status='analyzed'
           LEFT JOIN research_search_runs r ON e.source_type='research'
                AND r.research_id=e.source_id
                AND r.subject_id=e.subject_id AND r.goal_id=e.goal_id AND r.status='accepted'
           WHERE e.subject_id=? AND e.goal_id=? ORDER BY e.created_at DESC,e.rowid LIMIT ?""",
        (subject, goal["goal_id"], WINDOW + 1),
    ).fetchall()
    sources: set[str] = set()
    contents: set[str] = set()
    positive: set[str] = set()
    negative: set[str] = set()
    observations = candidates = increases = 0
    for row in rows[:WINDOW]:
        if _probability(row["progress_after"]) > _probability(row["progress_before"]):
            increases += 1
        if row["outcome"] == "informative":
            if not row["research_id"] or row["source_status"] != "accepted":
                raise ValueError("unbound research")
            candidates += 1
        if row["outcome"] != "progress":
            continue
        if (
            row["source_status"] != "succeeded"
            or not row["observation_id"]
            or not row["source_id"]
            or not isinstance(row["content_hash"], str)
            or len(row["content_hash"]) != 64
        ):
            raise ValueError("unbound observation")
        observations += 1
        sources.add(row["source_id"])
        digest = row["content_hash"]
        contents.add(digest)
        if row["observation_id"] in support:
            positive.add(digest)
        if row["observation_id"] in counter:
            negative.add(digest)
    return {
        "reference": content_hash([subject, goal["goal_id"]])[:10],
        "legacy_progress": _probability(goal["progress"]),
        "legacy_increases": increases,
        "evaluations": min(len(rows), WINDOW),
        "truncated": len(rows) > WINDOW,
        "candidate_runs": candidates,
        "sources": len(sources),
        "unique_content": len(contents),
        "duplicates": observations - len(contents),
        "support_only": len(positive - negative),
        "counter_only": len(negative - positive),
        "mixed": len(positive & negative),
        "unlinked": len(contents - positive - negative),
        "accepted_phases": milestones,
        "goal_acceptance": "not_assessed",
    }


def goal_shadow(c: sqlite3.Connection, subject: str, *, deadline: float) -> dict[str, Any]:
    """Use the caller's existing read-only snapshot, budget and subject scope."""
    _checkpoint(deadline)
    goals = c.execute(
        "SELECT goal_id,progress FROM goals WHERE subject_id=? AND status='active' "
        "ORDER BY rowid DESC LIMIT ?",
        (subject, GOALS + 1),
    ).fetchall()
    selected = goals[:GOALS]
    sample: dict[str, Any] = {
        "status": "ok",
        "scope": "active_goal_shadow_v1",
        "goals_truncated": len(goals) > GOALS,
        "subject_calibration": _calibration(c, subject),
        "goals": [],
        "window": WINDOW,
        "goal_limit": GOALS,
        "reviews_truncated": False,
        "executions_truncated": False,
    }
    if selected:
        support, counter, sample["reviews_truncated"] = _reviews(c, subject, deadline)
        milestones, sample["executions_truncated"] = _milestones(
            c, subject, {g["goal_id"] for g in selected}, deadline
        )
        for goal in selected:
            _checkpoint(deadline)
            receipts = milestones[goal["goal_id"]]
            result = _goal(c, subject, goal, support, counter, len(receipts))
            try:
                result["contract"] = assess_contract(
                    c,
                    subject,
                    goal["goal_id"],
                    receipts,
                    support,
                    counter,
                    reviews_truncated=sample["reviews_truncated"],
                    deadline=deadline,
                )
            except (ValueError, TypeError, KeyError, OverflowError):
                result["contract"] = {"status": "unavailable"}
            sample["goals"].append(result)
    _checkpoint(deadline)
    return sample
