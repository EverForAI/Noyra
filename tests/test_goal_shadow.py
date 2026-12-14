"""Independent signal fixtures; real ledger joins are also exercised by the workflow suites."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from noyra.core import Database, IdentityStore
from noyra.core.goal_milestones import PhaseReceipt, assess_contract
from noyra.core.goal_shadow import FORECASTS, GOALS, WINDOW, goal_shadow
from noyra.core.runtime_observation import RuntimeObserver
from noyra.core.types import canonical_json, content_hash


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    try:
        c.executescript("""
        CREATE TABLE goals(subject_id,goal_id,progress,status);
        CREATE TABLE predictions(subject_id,status,target_at,probability,outcome,
            brier_score,resolved_at);
        CREATE TABLE outcome_evaluations(subject_id,goal_id,source_type,source_id,source_status,
            outcome,progress_before,progress_after,observation_id,created_at);
        CREATE TABLE observations(subject_id,observation_id,source_id,status,content_hash);
        CREATE TABLE action_deliberation_runs(subject_id,goal_id,deliberation_id,observation_id,
            source_id,status);
        CREATE TABLE research_search_runs(subject_id,goal_id,research_id,status);
        CREATE TABLE epistemic_review_runs(subject_id,review_id,created_at,status,proposal_json,
            proposal_hash,applied_belief_ids_json,resolved_prediction_ids_json,summary,
            model_call_id,trigger_observation_id,state_hash);
        CREATE TABLE autonomous_project_executions(execution_id,subject_id,project_id,phase_id,
            execution_key,execution_type,workflow,status,research_id,action_id,model_call_id,
            artifact_path,artifact_hash,result_hash,error_code,created_at,updated_at,completed_at,
            acceptance_json);
        CREATE TABLE autonomous_projects(project_id,subject_id,goal_id,status,updated_at,
            acceptance_criteria_json);
        CREATE TABLE autonomous_project_phases(project_id,subject_id,phase_id,status,
            attempt_count,output_type,acceptance_criteria_json,position,phase_key,dependency_keys_json);
        INSERT INTO goals VALUES ('one','private-goal',0.35,'active'),
            ('two','foreign-goal',0.8,'active'),('one','done',1.0,'achieved');
        """)
        yield c
    finally:
        c.close()


def observation(c: sqlite3.Connection, index: int, content: str) -> None:
    c.execute(
        "INSERT INTO observations VALUES ('one', ?, ?, 'analyzed', ?)",
        (f"obs{index}", f"src{index}", content_hash(content)),
    )
    c.execute(
        "INSERT INTO action_deliberation_runs VALUES ('one','private-goal',?,?,?,'succeeded')",
        (index, f"obs{index}", f"src{index}"),
    )
    c.execute(
        """INSERT INTO outcome_evaluations VALUES
        ('one','private-goal','action',?,'succeeded','progress',0.1,0.15,?,?)""",
        (index, f"obs{index}", index),
    )


def review(
    c: sqlite3.Connection, positive: list[str], negative: list[str], subject: str = "one"
) -> None:
    proposal = {
        "belief_revisions": [
            {
                "belief_id": "private-belief",
                "supporting_observation_ids": positive,
                "counter_observation_ids": negative,
            }
        ]
    }
    state = {
        "model_call_id": "call",
        "status": "committed",
        "trigger_observation_id": "obs1",
        "belief_ids": ["private-belief"],
        "prediction_ids": [],
        "summary": "private-summary",
    }
    c.execute(
        """INSERT INTO epistemic_review_runs VALUES
        (?, 'r',1,'committed',?,?,?,'[]','private-summary','call','obs1',?)""",
        (
            subject,
            canonical_json(proposal),
            content_hash(proposal),
            canonical_json(state["belief_ids"]),
            content_hash(state),
        ),
    )


def test_distinct_sources_same_content_conflict_and_unrelated_material(
    db: sqlite3.Connection,
) -> None:
    for index, text in enumerate(("copy", "copy", "counter", "unrelated", "support")):
        observation(db, index, text)
    review(db, ["obs0", "obs4"], ["obs1", "obs2"])
    review(db, ["obs3"], [], "two")
    db.execute("PRAGMA query_only=ON")
    before = db.total_changes
    sample = goal_shadow(db, "one", deadline=float("inf"))
    assert db.total_changes == before and sample == goal_shadow(db, "one", deadline=float("inf"))
    assert all(
        key not in json.dumps(sample) for key in ("private-", "obs1", "src1", "foreign-goal")
    )
    (goal,) = sample["goals"]
    assert goal["legacy_increases"] == 5 and goal["legacy_progress"] == 0.35
    assert goal["sources"] == 5 and goal["duplicates"] == 1 and goal["unique_content"] == 4
    assert goal["support_only"] == goal["counter_only"] == goal["mixed"] == goal["unlinked"] == 1
    assert goal["accepted_phases"] == 0 and goal["goal_acceptance"] == "not_assessed"
    assert sample["subject_calibration"]["mean_brier"] is None


@pytest.mark.parametrize(
    "mismatch", ["foreign", "rejected", "pending", "corrupt_review", "broken_score"]
)
def test_missing_or_inconsistent_bindings_never_become_positive_signals(
    db: sqlite3.Connection, mismatch: str
) -> None:
    observation(db, 0, "text")
    review(db, ["obs0"], [])
    if mismatch == "foreign":
        db.execute("UPDATE action_deliberation_runs SET subject_id='two'")
    elif mismatch == "corrupt_review":
        db.execute("UPDATE epistemic_review_runs SET state_hash='incorrect'")
    elif mismatch == "broken_score":
        db.execute("INSERT INTO predictions VALUES ('one','resolved',1,0.9,0,0.01,2)")
    else:
        db.execute(
            "UPDATE observations SET status=?", ("new" if mismatch == "pending" else "rejected",)
        )
    with pytest.raises(ValueError):
        goal_shadow(db, "one", deadline=float("inf"))


def test_calibration_respects_score_tolerance_but_requires_resolution(
    db: sqlite3.Connection,
) -> None:
    db.execute("INSERT INTO predictions VALUES ('one','resolved',1,0.7,0,0.49,2)")
    assert (
        goal_shadow(db, "one", deadline=float("inf"))["subject_calibration"]["mean_brier"] == 0.49
    )
    db.execute("UPDATE predictions SET resolved_at=NULL")
    with pytest.raises(ValueError):
        goal_shadow(db, "one", deadline=float("inf"))


def test_old_attempt_is_not_a_milestone_and_invalid_current_receipt_is_unavailable(
    db: sqlite3.Connection,
) -> None:
    db.executescript("""
        INSERT INTO autonomous_projects VALUES ('p','one','private-goal','active',1,'["measure"]');
        INSERT INTO autonomous_project_phases VALUES ('p','one','f','completed',3,
            'self_experiment','["measure"]',1,'a','[]');
        INSERT INTO autonomous_project_executions
            (subject_id,project_id,phase_id,execution_key,execution_type,status,acceptance_json)
            VALUES ('one','p','f','p:f:1','self_experiment','succeeded','{}');
    """)
    assert goal_shadow(db, "one", deadline=float("inf"))["goals"][0]["accepted_phases"] == 0
    db.execute("UPDATE autonomous_project_executions SET execution_key='p:f:2'")
    with pytest.raises(ValueError, match="unsupported phase receipt"):
        goal_shadow(db, "one", deadline=float("inf"))


def test_rolling_windows_and_forecast_scope(db: sqlite3.Connection) -> None:
    for index in range(WINDOW + 1):
        observation(db, index, str(index))
    review(db, ["obs0"], [])
    db.executemany(
        "INSERT INTO predictions VALUES ('one','resolved',?,0.5,1,0.25,3)",
        [(i,) for i in range(FORECASTS + 1)],
    )
    db.execute(
        "INSERT INTO predictions VALUES ('two','resolved',999,1,0,1,4),"
        "('one','open',998,0.1,NULL,NULL,NULL)"
    )
    sample = goal_shadow(db, "one", deadline=float("inf"))
    (goal,) = sample["goals"]
    assert goal["truncated"] and goal["evaluations"] == goal["unlinked"] == WINDOW
    assert sample["subject_calibration"] == {
        "resolved": FORECASTS,
        "mean_brier": 0.25,
        "mean_bias": -0.5,
        "truncated": True,
    }
    db.executemany(
        "INSERT INTO goals VALUES ('one',?,0,'active')", [(str(i),) for i in range(GOALS)]
    )
    sample = goal_shadow(db, "one", deadline=float("inf"))
    assert sample["goals_truncated"] and len(sample["goals"]) == GOALS
    with pytest.raises(TimeoutError):
        goal_shadow(db, "one", deadline=0)


@pytest.mark.parametrize(
    "failure", [ValueError("invalid"), TimeoutError(), sqlite3.OperationalError("unavailable")]
)
def test_optional_sample_failure_preserves_main_observation(
    tmp_path: Path, failure: Exception
) -> None:
    database = Database(tmp_path / "subject.sqlite3")
    IdentityStore(database).ensure("one", content_hash("one"))
    with patch("noyra.core.runtime_observation.goal_shadow", side_effect=failure):
        result = RuntimeObserver(database.path, tmp_path, "one").snapshot(
            cognition_enabled=True, interval_seconds=30
        )
    assert result["database_observation"] == "ok" and result["model_sample"] is not None
    assert result["goal_shadow"] == {"status": "unavailable"}


@pytest.fixture
def contract_db(db: sqlite3.Connection) -> sqlite3.Connection:
    db.executescript("""
        ALTER TABLE observations ADD COLUMN injection_signals_json DEFAULT '[]';
        CREATE TABLE world_sources(subject_id,source_id,status);
        CREATE TABLE model_calls(subject_id,call_id,status,purpose);
        CREATE TABLE actions(subject_id,goal_id,project_id,phase_id,action_id,action_type,tool,
            status,result_json);
        ALTER TABLE research_search_runs ADD COLUMN project_id;
        ALTER TABLE research_search_runs ADD COLUMN phase_id;
        ALTER TABLE research_search_runs ADD COLUMN planner_call_id;
        ALTER TABLE research_search_runs ADD COLUMN accepted_source_ids_json;
        ALTER TABLE research_search_runs ADD COLUMN result_count;
        ALTER TABLE research_search_runs ADD COLUMN rounds_json;
        INSERT INTO autonomous_projects VALUES
            ('p','one','private-goal','completed',1,'["private-criteria"]');
        INSERT INTO autonomous_project_phases VALUES
            ('p','one','f1','completed',2,'research_note','["find"]',1,'a','[]'),
            ('p','one','f2','completed',2,'knowledge_collection','["verify"]',2,'b','["a"]');
    """)
    return db


def reading(c: sqlite3.Connection, n: int, text: str) -> PhaseReceipt:
    source, oid, phase, aid = f"src{n}", f"obs{n}", f"f{n}", f"action{n}"
    digest = content_hash(text)
    c.execute("INSERT INTO world_sources VALUES ('one',?,'active')", (source,))
    c.execute(
        "INSERT INTO observations VALUES ('one',?,?,'analyzed',?,'[]')", (oid, source, digest)
    )
    action = {
        "observation_id": oid,
        "observation_hash": digest,
        "observation_created": True,
        "source_id": source,
    }
    c.execute(
        """INSERT INTO actions VALUES ('one','private-goal','p',?,?,
              'web_read','safe_web_reader','succeeded',?)""",
        (phase, aid, canonical_json(action)),
    )
    rounds = [
        {
            "reading_format": "noyra-research-reading/v1",
            "readings": [
                {
                    "action_id": aid,
                    "observation_id": oid,
                    "source_id": source,
                    "content_hash": digest,
                }
            ],
        }
    ]
    c.execute(
        """INSERT INTO research_search_runs VALUES ('one','private-goal',?,'accepted',
              'p',?,'call',?,1,?)""",
        (f"r{n}", phase, canonical_json([source]), canonical_json(rounds)),
    )
    data = {
        "research_id": f"r{n}",
        "status": "accepted",
        "result_count": 1,
        "accepted_source_ids": [source],
    }
    return PhaseReceipt(
        "p",
        data,
        frozenset({"research_state", "research_sources", "research_model_call"}),
        f"r{n}",
        "call",
        content_hash(data),
    )


def assess(
    c: sqlite3.Connection,
    proofs: dict[str, PhaseReceipt],
    *,
    counter: bool = False,
    truncated: bool = False,
) -> dict[str, Any]:
    return assess_contract(
        c,
        "one",
        "private-goal",
        proofs,
        {"obs2"},
        {"obs1"} if counter else set(),
        reviews_truncated=truncated,
        deadline=float("inf"),
    )


def test_counterevidence_holds_dependent_milestone_preserving_receipts(
    contract_db: sqlite3.Connection,
) -> None:
    c = contract_db
    proofs = {"f1": reading(c, 1, "first"), "f2": reading(c, 2, "second")}
    c.execute("PRAGMA query_only=ON")
    before = c.total_changes
    supported = assess(c, proofs)
    assert supported["status"] == "project_supported" and supported["supported"] == 2
    assert "private-" not in json.dumps(supported)
    held = assess(c, proofs, counter=True)
    assert held["reference"] == supported["reference"] and held["held"] == 2
    assert [m["state"] for m in held["milestones"]] == ["counterevidence", "dependency_held"]
    assert [m["receipt"] for m in held["milestones"]] == [
        m["receipt"] for m in supported["milestones"]
    ]
    assert assess(c, proofs, truncated=True)["milestones"][0]["state"] == "incomplete_history"
    assert assess(c, proofs) == supported and c.total_changes == before


@pytest.mark.parametrize(
    ("damage", "state"),
    [
        ("UPDATE actions SET goal_id='other' WHERE phase_id='f2'", "invalidated"),
        ("UPDATE actions SET project_id='other' WHERE phase_id='f2'", "invalidated"),
        ("UPDATE observations SET subject_id='other' WHERE observation_id='obs2'", "invalidated"),
        ("UPDATE world_sources SET status='blocked' WHERE source_id='src2'", "invalidated"),
        ("UPDATE research_search_runs SET rounds_json='[]' WHERE phase_id='f2'", "invalidated"),
        ("UPDATE actions SET result_json='{}' WHERE phase_id='f2'", "invalidated"),
        (None, "duplicate"),
    ],
)
def test_receipt_cannot_borrow_missing_or_repeated_material(
    contract_db: sqlite3.Connection, damage: str | None, state: str
) -> None:
    c = contract_db
    proofs = {
        "f1": reading(c, 1, "first"),
        "f2": reading(c, 2, "first" if not damage else "second"),
    }
    if damage:
        c.execute(damage)
    result = assess(c, proofs)
    assert result["status"] == "review_required" and result["supported"] == 1
    assert result["milestones"][1]["state"] == state


def test_project_choice_does_not_merge_old_or_foreign_contracts(
    contract_db: sqlite3.Connection,
) -> None:
    c = contract_db
    proofs = {"f1": reading(c, 1, "one"), "f2": reading(c, 2, "two")}
    c.execute(
        "INSERT INTO autonomous_projects VALUES ('other','two','private-goal','active',2,'[]')"
    )
    assert assess(c, proofs)["status"] == "project_supported"
    c.execute("UPDATE autonomous_projects SET status='abandoned'")
    assert assess(c, proofs)["status"] == "abandoned"
    c.execute("UPDATE autonomous_projects SET status='active' WHERE subject_id='one'")
    assert assess(c, {})["milestones"][0]["state"] == "missing_receipt"
    c.execute(
        "UPDATE autonomous_project_phases SET dependency_keys_json=? WHERE position=1",
        (canonical_json(["b"]),),
    )
    with pytest.raises(ValueError, match="invalid phase order"):
        assess(c, proofs)


def test_delivery_requires_exact_purpose_and_passed_test_receipt(
    contract_db: sqlite3.Connection,
) -> None:
    c = contract_db
    c.execute(
        "UPDATE autonomous_project_phases SET output_type='software_prototype' WHERE position=2"
    )
    c.execute(
        "INSERT INTO model_calls VALUES ('one','writer','succeeded',?)",
        ("autonomous_project_software:p:f2",),
    )
    data = {
        "build": {"status": "passed", "checks": ["index.html"]},
        "tests": {
            "status": "passed",
            "format": "noyra-prototype-tests/v1",
            "test_count": 1,
            "checks": [{"path": "index.html"}],
        },
    }
    proof = PhaseReceipt(
        "p",
        data,
        frozenset(
            {
                "software_model_call",
                "atomic_publication",
                "handle_relative_paths",
                "prototype_build",
                "prototype_tests",
            }
        ),
        None,
        "writer",
        content_hash(data),
    )
    proofs = {"f1": reading(c, 1, "one"), "f2": proof}
    assert assess(c, proofs)["status"] == "project_supported"
    c.execute("UPDATE model_calls SET purpose='unrelated'")
    assert assess(c, proofs)["milestones"][1]["state"] == "invalidated"


def test_unrelated_support_and_mismatched_project_never_count(
    contract_db: sqlite3.Connection,
) -> None:
    c = contract_db
    proofs = {"f1": reading(c, 1, "first"), "f2": reading(c, 2, "second")}
    result = assess_contract(
        c,
        "one",
        "private-goal",
        proofs,
        {"elsewhere"},
        {"unrelated"},
        reviews_truncated=False,
        deadline=float("inf"),
    )
    assert [item["state"] for item in result["milestones"]] == ["supported", "unconfirmed"]
    c.execute("UPDATE autonomous_projects SET project_id='new'")
    c.execute("UPDATE autonomous_project_phases SET project_id='new'")
    assert assess(c, proofs)["supported"] == 0


def test_measurement_is_not_proof_of_improvement(contract_db: sqlite3.Connection) -> None:
    c = contract_db
    c.execute("UPDATE autonomous_project_phases SET output_type='self_experiment' WHERE position=2")
    check = frozenset(
        {"self_experiment_baseline", "self_experiment_follow_up", "self_experiment_delta"}
    )
    proof = PhaseReceipt("p", {"delta": {"count": 1}}, check, None, None, "x" * 64)
    result = assess(c, {"f1": reading(c, 1, "one"), "f2": proof})
    assert result["milestones"][1]["state"] == "measurement_only"
    assert result["held"] == 1 and result["supported"] == 1
