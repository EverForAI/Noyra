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
from noyra.core.goal_contract import LIMIT
from noyra.core.goal_evidence import PAGE, ReviewHistory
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
            acceptance_criteria_json,created_at DEFAULT '2026-07-01T00:00:00+00:00');
        CREATE TABLE autonomous_project_phases(project_id,subject_id,phase_id,status,
            attempt_count,output_type,acceptance_criteria_json,position,phase_key,
            dependency_keys_json);
        CREATE TABLE goal_revisions(goal_id,revision_number,title,description,status,priority,
            commitment,progress,emotional_pressure,state_hash,created_at,causal_source_ids_json);
        ALTER TABLE goals ADD COLUMN current_revision DEFAULT 1;
        ALTER TABLE goals ADD COLUMN state_hash;
        ALTER TABLE goals ADD COLUMN title;
        ALTER TABLE goals ADD COLUMN description;
        INSERT INTO goals(subject_id,goal_id,progress,status) VALUES
            ('one','private-goal',0.35,'active'),
            ('two','foreign-goal',0.8,'active'),('one','done',1.0,'achieved');
        """)
        yield c
    finally:
        c.close()


def observation(c: sqlite3.Connection, index: int, content: str) -> None:
    c.execute(
        "INSERT INTO observations(subject_id,observation_id,source_id,status,content_hash) "
        "VALUES ('one', ?, ?, 'analyzed', ?)",
        (f"obs{index}", f"src{index}", content_hash(content)),
    )
    c.execute(
        "INSERT INTO action_deliberation_runs(subject_id,goal_id,deliberation_id,observation_id,"
        "source_id,status) VALUES ('one','private-goal',?,?,?,'succeeded')",
        (index, f"obs{index}", f"src{index}"),
    )
    c.execute(
        """INSERT INTO outcome_evaluations(subject_id,goal_id,source_type,source_id,source_status,
        outcome,progress_before,progress_after,observation_id,created_at) VALUES
        ('one','private-goal','action',?,'succeeded','progress',0.1,0.15,?,?)""",
        (index, f"obs{index}", index),
    )


def review(
    c: sqlite3.Connection,
    positive: list[str],
    negative: list[str],
    subject: str = "one",
    *,
    day: int = 2,
    belief: str = "private-belief",
) -> None:
    proposal = {
        "belief_revisions": [
            {
                "belief_id": belief,
                "supporting_observation_ids": positive,
                "counter_observation_ids": negative,
            }
        ]
    }
    state = {
        "model_call_id": "call",
        "status": "committed",
        "trigger_observation_id": "obs1",
        "belief_ids": [belief],
        "prediction_ids": [],
        "summary": "private-summary",
    }
    c.execute(
        """INSERT INTO epistemic_review_runs VALUES
        (?, 'r',?,'committed',?,?,?,'[]','private-summary','call','obs1',?)""",
        (
            subject,
            stamp(day),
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
        INSERT INTO autonomous_projects(project_id,subject_id,goal_id,status,
            updated_at,acceptance_criteria_json) VALUES
            ('p','one','private-goal','active',1,'["measure"]');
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
        "INSERT INTO goals(subject_id,goal_id,progress,status) VALUES ('one',?,0,'active')",
        [(str(i),) for i in range(GOALS)],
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
        INSERT INTO autonomous_projects(project_id,subject_id,goal_id,status,
            updated_at,acceptance_criteria_json) VALUES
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
    assert supported["milestones"][1]["research"] == dict(
        reads=1, sources=1, distinct=1, repeated=0, support=1, counter=0
    )
    assert assess(c, proofs, truncated=True)["milestones"][0]["research"]["counter"] is None
    held = assess(c, proofs, counter=True)
    assert held["milestones"][0]["research"]["counter"] == 1
    assert held["milestones"][1]["research"] is None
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
    if state == "duplicate":
        assert result["milestones"][1]["research"]["repeated"] == 1
    elif state == "invalidated":
        assert result["milestones"][1]["research"] is None


def test_project_choice_does_not_merge_old_or_foreign_contracts(
    contract_db: sqlite3.Connection,
) -> None:
    c = contract_db
    proofs = {"f1": reading(c, 1, "one"), "f2": reading(c, 2, "two")}
    c.execute(
        "INSERT INTO autonomous_projects(project_id,subject_id,goal_id,status,"
        "updated_at,acceptance_criteria_json) VALUES ('other','two','private-goal','active',2,'[]')"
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


def stamp(day: int) -> str:
    return f"2026-07-{day:02d}T00:00:00+00:00"


def revision(
    c: sqlite3.Connection,
    number: int,
    *,
    title: str = "private-goal-title",
    day: int = 1,
    obs: int | None = None,
) -> None:
    state = {
        "title": title,
        "description": "private-goal-definition",
        "status": "active",
        "priority": 0.3,
        "commitment": 0.6,
        "progress": 0.35,
        "emotional_pressure": 0.1,
    }
    digest = content_hash(state)
    causes = [] if obs is None else [f"event{obs}", f"evaluation{obs}"]
    c.execute(
        "INSERT INTO goal_revisions VALUES ('private-goal',?,?,?,?,?,?,?,?,?,?,?)",
        (number, *state.values(), digest, stamp(day), canonical_json(causes)),
    )
    c.execute(
        "UPDATE goals SET current_revision=?,state_hash=?,title=?,description=? "
        "WHERE goal_id='private-goal'",
        (number, digest, title, state["description"]),
    )


def bind(c: sqlite3.Connection, n: int, day: int) -> None:
    observation(c, n, f"material{n}")
    c.execute("INSERT INTO world_sources VALUES ('one',?,'active')", (f"src{n}",))
    c.execute("UPDATE observations SET event_id=? WHERE observation_id=?", (f"event{n}", f"obs{n}"))
    c.execute(
        "UPDATE action_deliberation_runs SET created_at=? WHERE deliberation_id=?", (stamp(day), n)
    )
    c.execute(
        "UPDATE outcome_evaluations SET evidence_event_id=? WHERE source_id=?",
        (f"evaluation{n}", n),
    )
    revision(c, n + 2, day=day, obs=n)


@pytest.fixture
def standalone(db: sqlite3.Connection) -> sqlite3.Connection:
    db.executescript("""
        ALTER TABLE observations ADD COLUMN injection_signals_json DEFAULT '[]';
        ALTER TABLE observations ADD COLUMN event_id;
        ALTER TABLE action_deliberation_runs ADD COLUMN created_at;
        ALTER TABLE outcome_evaluations ADD COLUMN evidence_event_id;
        CREATE TABLE world_sources(subject_id,source_id,status);
    """)
    revision(db, 1)
    return db


def independent(c: sqlite3.Connection, h: ReviewHistory | None = None) -> dict[str, Any]:
    sample = goal_shadow(c, "one", deadline=float("inf"), history=h)
    goal = sample["goals"][0]
    assert goal["goal_acceptance"] == "not_assessed" and goal["legacy_progress"] == 0.35
    assert "private-" not in json.dumps(goal)
    return dict(goal["independent"])


def test_long_history_restart_and_same_belief_recovery(standalone: sqlite3.Connection) -> None:
    c = standalone
    h = ReviewHistory()
    bind(c, 0, 1)
    review(c, [], ["obs0"])
    for _ in range(2 * PAGE):
        review(c, ["unrelated"], [], day=3)
    assert independent(c, h)["status"] == "replaying"
    assert independent(c, h)["status"] == "replaying"
    held = independent(c, h)
    assert held["status"] == "counterevidence" and held["unresolved"] == 1
    bind(c, 1, 4)
    bind(c, 2, 5)
    review(c, ["obs1", "obs2"], [], day=6, belief="elsewhere")
    assert independent(c, h)["status"] == "counterevidence"
    review(c, ["obs1"], [], day=6)
    assert independent(c, h)["status"] == "counterevidence"
    review(c, ["obs2"], [], day=6)
    restored = independent(c, h)
    assert restored["status"] == "corroborated_again" and restored["objections"] == 1
    assert held["reference"] == restored["reference"]
    c.execute("PRAGMA query_only=ON")
    before = c.total_changes
    restarted = ReviewHistory()
    for _ in range(3):
        replay = independent(c, restarted)
    assert replay == restored and c.total_changes == before


def test_redefinition_and_revert_never_reuse_previous_credit(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    bind(c, 0, 1)
    bind(c, 1, 1)
    review(c, ["obs0", "obs1"], [])
    first = independent(c)
    assert first["status"] == "corroborated"
    revision(c, 4, day=3)
    assert independent(c) == first
    revision(c, 5, title="different", day=4)
    second = independent(c)
    assert second["previous"] == first["reference"] and second["status"] == "needs_evidence"
    revision(c, 6, day=5)
    third = independent(c)
    assert third["previous"] == second["reference"] and third["reference"] != first["reference"]
    assert third["excluded"] == 2 and third["first_revision"] == 6


def test_replayed_material_and_invalid_source_do_not_restore(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    for n, day in enumerate((1, 3, 4)):
        bind(c, n, day)
    review(c, [], ["obs0"])
    review(c, ["obs1", "obs2"], [], day=5)
    c.execute(
        "UPDATE observations SET content_hash=? WHERE observation_id='obs2'",
        (content_hash("material1"),),
    )
    assert independent(c)["status"] == "counterevidence"
    c.execute(
        "UPDATE observations SET content_hash=? WHERE observation_id='obs2'",
        (content_hash("material2"),),
    )
    c.execute("UPDATE world_sources SET status='blocked' WHERE source_id='src1'")
    assert independent(c)["invalid"] == 1 and independent(c)["unresolved"] == 1
    c.execute("UPDATE goal_revisions SET state_hash='wrong' WHERE revision_number=2")
    assert independent(c)["status"] == "unavailable"


def test_superseded_project_is_not_bound_to_new_definition(contract_db: sqlite3.Connection) -> None:
    from noyra.core.goal_evidence import instant

    result = assess_contract(
        contract_db,
        "one",
        "private-goal",
        {},
        {"obs2"},
        set(),
        reviews_truncated=False,
        definition_since=instant(stamp(2)),
        deadline=float("inf"),
    )
    assert result == {"status": "prior_version"}


def test_backdated_review_and_replay_are_subject_scoped(standalone: sqlite3.Connection) -> None:
    c = standalone
    bind(c, 0, 1)
    bind(c, 1, 1)
    review(c, ["obs0", "obs1"], [], day=5)
    h = ReviewHistory()
    assert independent(c, h)["status"] == "corroborated"
    for _ in range(2 * PAGE):
        review(c, [], ["obs1"], "two")
    assert independent(c, h)["status"] == "replaying"
    assert independent(c, h)["status"] == "corroborated"
    review(c, [], ["obs1"], day=4)
    assert independent(c, h)["status"] == "counterevidence"
    assert h.links == 3


def test_repeated_updates_cannot_silently_truncate_evidence(standalone: sqlite3.Connection) -> None:
    c = standalone
    for n in range(2, LIMIT * 3 + 2):
        revision(c, n)
    h = ReviewHistory()
    assert independent(c, h)["status"] == "unknown_version"
    assert independent(c, h)["status"] == "unknown_version"
    assert independent(c, h)["status"] == "needs_evidence"


def test_partial_history_cannot_credit_support_and_timeout_resumes(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    h = ReviewHistory()
    bind(c, 0, 1)
    bind(c, 1, 1)
    review(c, ["obs0", "obs1"], [])
    for _ in range(PAGE):
        review(c, ["other"], [])
    review(c, [], ["obs0"], day=3)
    with (
        patch("noyra.core.goal_evidence.time.monotonic", side_effect=[1.0, 3.0]),
        pytest.raises(TimeoutError),
    ):
        h.advance(c, "one", 2.0)
    assert not h.complete and h.cursor == 1 and h.links == 2
    sample = goal_shadow(c, "one", deadline=float("inf"), history=h)
    assert sample["review_history"] == "replaying"
    assert sample["goals"][0]["support_only"] == 0
    assert sample["goals"][0]["independent"]["status"] == "replaying"
    assert independent(c, h)["status"] == "counterevidence"
    assert h.links == 4
    h.advance(c, "two", float("inf"))
    assert not h.definitions and not h.support and not h.counter and not h.first_citation


def test_late_backdated_objection_cannot_use_earlier_reviews_for_recovery(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    for n, day in enumerate((1, 4, 5)):
        bind(c, n, day)
    review(c, ["obs1", "obs2"], [], day=6)
    h = ReviewHistory()
    assert independent(c, h)["status"] == "corroborated"
    review(c, [], ["obs0"], day=2)
    assert independent(c, h)["status"] == "counterevidence"
    assert independent(c) == independent(c, h)


def test_republished_old_material_is_not_fresh_after_objection(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    for n, day in enumerate((1, 1, 4, 5)):
        bind(c, n, day)
    review(c, [], ["obs0"], day=2)
    c.execute(
        "UPDATE observations SET content_hash=? WHERE observation_id='obs2'",
        (content_hash("material1"),),
    )
    review(c, ["obs2", "obs3"], [], day=6)
    assert independent(c)["status"] == "counterevidence"


def test_revision_pairs_survive_separate_references_but_not_split_proof(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    bind(c, 0, 1)
    bind(c, 1, 1)
    revision(c, 4, obs=1)
    c.execute(
        "UPDATE goal_revisions SET causal_source_ids_json=? WHERE revision_number=3",
        (canonical_json(["event1"]),),
    )
    review(c, ["obs0", "obs1"], [])
    assert independent(c)["status"] == "corroborated"
    c.execute(
        "UPDATE goal_revisions SET causal_source_ids_json=? WHERE revision_number=4",
        (canonical_json(["evaluation1"]),),
    )
    assert independent(c)["status"] == "incomplete_evaluations"


def test_previous_version_does_not_spend_new_version_capacity(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    h = ReviewHistory()
    for n in range(LIMIT + 1):
        bind(c, n, 1)
    assert independent(c, h)["status"] == "unknown_version"
    assert independent(c, h)["status"] == "replaying"
    assert independent(c, h)["status"] == "incomplete_evaluations"
    revision(c, LIMIT + 3, title="new terms", day=2)
    revision(c, LIMIT + 4, day=3)
    bind(c, LIMIT + 3, 4)
    bind(c, LIMIT + 4, 5)
    review(c, [f"obs{LIMIT + 3}", f"obs{LIMIT + 4}"], [], day=6)
    assert independent(c, h)["status"] == "replaying"
    result = independent(c, h)
    assert result["status"] == "corroborated" and result["excluded"] == LIMIT + 1
    assert result["observations"] == 2 and independent(c, h) == result


def test_long_unrelated_evaluation_tail_converges_on_reopen(
    standalone: sqlite3.Connection, tmp_path: Path
) -> None:
    c = standalone
    bind(c, 0, 1)
    bind(c, 1, 1)
    review(c, ["obs0", "obs1"], [])
    c.executemany(
        "INSERT INTO outcome_evaluations(subject_id,goal_id,outcome,source_id) "
        "VALUES ('two','foreign-goal','failure',?)",
        [(i,) for i in range(3 * LIMIT)],
    )
    c.execute("CREATE INDEX goal_time ON outcome_evaluations(subject_id,goal_id,created_at DESC)")
    c.commit()
    path = tmp_path / "shadow.sqlite3"
    disk = sqlite3.connect(path)
    try:
        c.backup(disk)
    finally:
        disk.close()
    h = ReviewHistory()
    for page in range(4):
        ro = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        try:
            ro.execute("PRAGMA query_only=ON")
            result = independent(ro, h)
            assert result["status"] == ("replaying" if page < 3 else "corroborated")
            assert ro.total_changes == 0
        finally:
            ro.close()
    assert len(h.definitions["private-goal"].evaluations) == 2
    c.execute("UPDATE world_sources SET status='blocked' WHERE source_id='src1'")
    assert independent(c, h)["status"] == "invalidated"


def test_backdated_action_linked_to_new_version_holds_judgment(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    revision(c, 2, title="changed", day=2)
    revision(c, 3, day=3)
    bind(c, 2, 2)
    bind(c, 3, 4)
    bind(c, 4, 5)
    review(c, ["obs3", "obs4"], [], day=6)
    review(c, [], ["obs2"], day=7)
    assert independent(c)["status"] == "incomplete_evaluations"


# Only the ordered receipts are input to the observer. The opaque case IDs and
# the expected decisions are test-side only. Every trace has the same number
# of successful reads, numerical increases and recorded final progress.
@pytest.mark.parametrize(
    ("case", "expected", "objections", "unresolved"),
    [
        ("a17", "needs_second_source", 0, 0),
        ("b22", "needs_review", 0, 0),
        ("c34", "counterevidence", 1, 1),
        ("d09", "corroborated_again", 1, 0),
        ("e51", "corroborated", 0, 0),
        ("f08", "counterevidence", 1, 1),
        ("g72", "needs_second_source", 0, 0),
    ],
)
def test_blinded_progress_contrasts(
    standalone: sqlite3.Connection, case: str, expected: str, objections: int, unresolved: int
) -> None:
    c = standalone
    for i, day in enumerate((1, 3, 4)):
        bind(c, i, day)
    if case == "a17":
        c.execute("UPDATE observations SET content_hash=?", (content_hash("reprint"),))
    if case == "b22":
        review(c, ["not-bound"], [], day=5)
    elif case == "g72":
        review(c, ["obs1"], [], day=5)
        review(c, ["obs2"], [], day=5, belief="another")
    else:
        if case == "d09":
            review(c, [], ["obs0"], day=2)
        review(c, ["obs1", "obs2"], [], day=5)
        if case == "c34":
            review(c, [], ["obs0"], day=6)
        if case == "f08":
            # The late objection is backdated; re-reviewing the same two
            # documents must not be mistaken for two new documents.
            review(c, [], ["obs0"], day=2)
            review(c, ["obs1", "obs2"], [], day=7)
    c.execute("PRAGMA query_only=ON")
    before = c.total_changes
    h = ReviewHistory()
    sample = goal_shadow(c, "one", deadline=float("inf"), history=h)
    (goal,) = sample["goals"]
    assert goal["legacy_progress"] == 0.35 and goal["legacy_increases"] == 3
    assert goal["goal_acceptance"] == "not_assessed" and goal["accepted_phases"] == 0
    rule = goal["independent"]
    assert (rule["status"], rule["objections"], rule["unresolved"]) == (
        expected,
        objections,
        unresolved,
    )
    assert goal["progress_comparison"] == (
        "review_evidence"
        if unresolved
        else "corroborated"
        if expected in {"corroborated", "corroborated_again"}
        else "increase_without_corroboration"
    )
    assert independent(c, h) == independent(c) == rule
    assert c.total_changes == before


def test_goal_replay_shares_a_physical_page_without_cross_credit(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    bind(c, 0, 1)
    bind(c, 1, 1)
    review(c, ["obs0", "obs1"], [])
    for index in range(GOALS - 1):
        name = f"goal-{index}"
        c.execute(
            "INSERT INTO goals SELECT subject_id,?,progress,status,1,state_hash,title,description "
            "FROM goals WHERE goal_id='private-goal'",
            (name,),
        )
        c.execute(
            "INSERT INTO goal_revisions SELECT ?,revision_number,title,description,status,"
            "priority,commitment,progress,emotional_pressure,state_hash,created_at,"
            "causal_source_ids_json FROM goal_revisions WHERE revision_number=1 "
            "AND goal_id='private-goal'",
            (name,),
        )
    c.execute("CREATE INDEX goal_time ON outcome_evaluations(subject_id,goal_id,created_at DESC)")
    c.executemany(
        "INSERT INTO outcome_evaluations(subject_id,goal_id,outcome,source_id) "
        "VALUES ('two','private-goal','progress',?)",
        ((i,) for i in range(16 * LIMIT)),
    )
    for i in range(PAGE * 8):
        review(c, [f"other-{i}"], [])
    review(c, [], ["obs0"], day=4)
    h = ReviewHistory()
    c.execute("PRAGMA query_only=ON")
    queries: list[str] = []
    c.set_trace_callback(queries.append)
    for i in range(17):
        queries.clear()
        sample = goal_shadow(c, "one", deadline=float("inf"), history=h)
        states = [g["independent"]["status"] for g in sample["goals"]]
        assert states == (
            ["replaying"] * GOALS
            if i < 16
            else ["needs_evidence"] * (GOALS - 1) + ["counterevidence"]
        )
        assert sum("e.rowid>" in q for q in queries) == 1
    assert h.links == PAGE * 8 + 3
    assert sum(len(d.evaluations) for d in h.definitions.values()) == 2
    c.set_trace_callback(None)
    c.execute("PRAGMA query_only=OFF")
    revision(c, 4, title="different outcome", day=5)
    # Only the changed goal replays from the start; the others stay current.
    states = [
        g["independent"]["status"]
        for g in goal_shadow(c, "one", deadline=float("inf"), history=h)["goals"]
    ]
    assert states == ["needs_evidence"] * (GOALS - 1) + ["replaying"]
    for _ in range(16):
        sample = goal_shadow(c, "one", deadline=float("inf"), history=h)
    assert sample["goals"][-1]["independent"]["excluded"] == 2


def test_citation_history_survives_reprints_and_new_objections(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    h = ReviewHistory()
    for i, day in enumerate((1, 4, 5, 6, 7)):
        bind(c, i, day)
    review(c, ["obs1"], [], day=5, belief="other")
    review(c, [], ["obs0"], day=2)
    c.execute(
        "UPDATE observations SET content_hash=? WHERE observation_id='obs2'",
        (content_hash("material1"),),
    )
    review(c, ["obs2", "obs3"], [], day=8)
    assert independent(c, h)["status"] == "counterevidence"
    review(c, ["obs4"], [], day=9)
    assert independent(c, h)["status"] == "corroborated_again"
    review(c, [], ["obs0"], day=3)
    review(c, ["obs3", "obs4"], [], day=10)
    assert independent(c, h)["status"] == "counterevidence"
    assert independent(c, h) == independent(c)


def test_evaluation_page_timeout_resumes_without_double_credit(
    standalone: sqlite3.Connection,
) -> None:
    from noyra.core.goal_contract import evaluate_goal

    c = standalone
    h = ReviewHistory()
    assert independent(c, h)["status"] == "needs_evidence"
    bind(c, 0, 1)
    bind(c, 1, 1)
    review(c, ["obs0", "obs1"], [])
    h.advance(c, "one", float("inf"))
    # Anchor and two new revisions, then stop between the two progress rows.
    with (
        patch("noyra.core.goal_contract.time.monotonic", side_effect=[1, 1, 1, 1, 3]),
        pytest.raises(TimeoutError),
    ):
        evaluate_goal(c, "one", "private-goal", h, 2, {})
    assert len(h.definitions["private-goal"].evaluations) == 1
    assert independent(c, h) == independent(c)
    assert independent(c, h)["observations"] == 2


def test_capacity_failure_does_not_partially_apply_or_forget_an_objection(
    standalone: sqlite3.Connection,
) -> None:
    c = standalone
    for i in range(3):
        bind(c, i, 1)
    review(c, ["obs0", "obs1"], [])
    h = ReviewHistory()
    assert independent(c, h)["status"] == "corroborated"
    review(c, ["new"], ["obs2"], day=3)
    with (
        patch("noyra.core.goal_evidence.MAX_LINKS", 3),
        pytest.raises(ValueError, match="capacity"),
    ):
        independent(c, h)
    assert not h.complete and h.cursor == 1 and h.links == 2
    assert set(h.first_citation) == {"obs0", "obs1"}
    assert independent(c, h)["status"] == "counterevidence"
    assert h.links == 4 and independent(c, h) == independent(c)


def test_targeted_gap_ignores_other_subjects_and_resets_on_new_definition(
    standalone: sqlite3.Connection,
) -> None:
    from noyra.core.goal_contract import goal_evidence_gap
    from noyra.mind import BeliefStore

    c = standalone
    c.execute(
        "CREATE TABLE beliefs(subject_id,belief_id,proposition,proposition_hash,"
        "confidence,scope,status,current_revision,created_at,reviewed_at,state_hash)"
    )
    for subject, confidence in (("one", 0.95), ("two", 0.1)):
        c.execute(
            "INSERT INTO beliefs VALUES (?, 'private-belief', 'fact', ?, ?, "
            "'topic','active',1,?,?,?)",
            (
                subject,
                content_hash("fact"),
                confidence,
                stamp(1),
                stamp(1),
                BeliefStore._state_hash("fact", confidence, "active", "topic"),
            ),
        )
    history = ReviewHistory()

    def gap() -> float:
        return goal_evidence_gap(c, "one", "private-goal", history, float("inf"))

    assert gap() == 0.5
    bind(c, 0, 1)
    assert gap() == 0.65
    review(c, ["obs0"], [], day=2)
    assert gap() == 0.6
    bind(c, 1, 3)
    review(c, ["obs0", "obs1"], [], day=4)
    assert gap() == 0.2
    # Same subject and same title, but no shared goal revision or evaluation.
    c.execute(
        "INSERT INTO goals SELECT subject_id,'other',0.35,status,1,state_hash,"
        "title,description FROM goals WHERE goal_id='private-goal'"
    )
    c.execute(
        "INSERT INTO goal_revisions SELECT 'other',revision_number,title,description,"
        "status,priority,commitment,progress,emotional_pressure,state_hash,created_at,"
        "causal_source_ids_json FROM goal_revisions WHERE revision_number=1 "
        "AND goal_id='private-goal'"
    )
    assert goal_evidence_gap(c, "one", "other", history, float("inf")) == 0.5
    assert gap() == 0.2
    review(c, [], ["obs0"], day=5)
    assert gap() == 0.85
    revision(c, 4, title="new target", day=6)
    assert gap() == 0.5
    sample = goal_shadow(c, "one", deadline=float("inf"))
    assert sample["goals"][-1]["progress_comparison"] == "different_scope"
