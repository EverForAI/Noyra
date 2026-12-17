from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch

import pytest

from noyra.core import Database, IdentityStore, SubjectKernel
from noyra.core.admission import OperationInvalidated, bind_lease
from noyra.core.errors import IntegrityError
from noyra.core.fair_scheduling import WORKFLOWS, FairScheduler, ScheduleState, WorkflowOutcome
from noyra.core.scheduling_clock import CooldownClock
from noyra.core.types import canonical_json, content_hash
from noyra.model import BudgetLimits, ModelLedger
from noyra.model.errors import BudgetExhaustedError


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = Database(tmp_path / "scheduler.sqlite3", strict_schema_contract=True)
    IdentityStore(db).ensure("one", content_hash("fixture-one"))
    IdentityStore(db).ensure("two", content_hash("fixture-two"))
    return db


@pytest.mark.asyncio
async def test_continuous_first_workflow_cannot_starve_other_service_slots(
    database: Database,
) -> None:
    mono = [0.0]
    now = [datetime(2026, 8, 15, tzinfo=UTC)]

    def make() -> FairScheduler:
        return FairScheduler(
            database, "one", clock=lambda: now[0].isoformat(), monotonic_clock=lambda: mono[0]
        )

    scheduler = make()
    visited = []

    async def dispatch(name: str) -> WorkflowOutcome:
        visited.append(name)
        return WorkflowOutcome("fixture_committed", did_execute=True, made_progress=True)

    for index in range(len(WORKFLOWS) * 3):
        if index % 5 == 0:
            scheduler = make()  # restart cannot restore first-slot priority
        assert await scheduler.run(dispatch, active=lambda: True) == "fixture_committed"
        mono[0] += 30
        now[0] += timedelta(seconds=30)
    assert visited == list(WORKFLOWS) * 3
    with database.connection() as c:
        assert c.execute("SELECT COUNT(*) FROM autonomy_schedule_state").fetchone()[0] == 1
        assert ScheduleState.read_connection(c, "two")["turn"] == 0


@pytest.mark.asyncio
async def test_wait_replay_and_budget_results_yield_without_claiming_activity(
    database: Database,
) -> None:
    scheduler = FairScheduler(database, "one")
    visited = []

    async def dispatch(name: str) -> str | None:
        visited.append(name)
        if name == "self_modification":
            return "memory_consolidation_replayed"
        if name == "motivation":
            return "motivation_development_budget_exhausted"
        if name == "world_acquisition":
            return "observation_unchanged"
        return None

    assert await scheduler.run(dispatch, active=lambda: True) == "observation_unchanged"
    assert visited == list(WORKFLOWS)
    state = scheduler.state.read()
    assert not any(r["did_execute"] or r["made_progress"] for r in state["workflows"].values())
    assert state["workflows"]["motivation"]["next_due_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["world_fetch_failed", "world_observation_too_large"])
async def test_world_failure_consumes_one_attempt_but_backs_off_without_progress(
    database: Database, reason: str
) -> None:
    now = datetime(2026, 8, 15, tzinfo=UTC)
    scheduler = FairScheduler(database, "one", clock=now.isoformat, monotonic_clock=lambda: 0.0)
    visited: list[str] = []

    async def dispatch(name: str) -> str | None:
        visited.append(name)
        return reason if name == "world_acquisition" else None

    assert await scheduler.run(dispatch, active=lambda: True) == reason
    assert visited[-1] == "world_acquisition"
    record = scheduler.state.read()["workflows"]["world_acquisition"]
    assert record["did_execute"]
    assert not record["state_changed"] and not record["made_progress"]
    assert not record["evidence_gain"] and not record["goal_progress"]
    assert not record["learning_eligible"] and record["last_progress_at"] is None
    assert record["next_due_at"] == (now + timedelta(seconds=60)).isoformat()
    visited.clear()
    await scheduler.run(dispatch, active=lambda: True)
    assert visited[0] == "world_cognition" and "world_acquisition" not in visited


@pytest.mark.asyncio
async def test_project_wait_rotates_target_without_deferring_whole_lane(database: Database) -> None:
    scheduler = FairScheduler(database, "one", monotonic_clock=lambda: 0.0)
    targets: list[str] = []

    async def dispatch(name: str) -> WorkflowOutcome | None:
        if name != "project_review":
            return None
        target = scheduler.next_target(name, ["a", "b"])
        assert target is not None
        targets.append(target)
        return replace(WorkflowOutcome.legacy("help_delivery_unknown"), target_id=target)

    for _ in range(2):
        await scheduler.run(dispatch, active=lambda: True)
        record = scheduler.state.read()["workflows"]["project_review"]
        assert record["wait_reason"] == "help_delivery_unknown" and record["next_due_at"] is None
        assert not record["did_execute"] and not record["made_progress"]
    assert targets == ["a", "b"]


@pytest.mark.asyncio
async def test_terminal_evaluation_persists_process_and_evidence_semantics(
    database: Database,
) -> None:
    scheduler = FairScheduler(database, "one")

    async def dispatch(name: str) -> str | None:
        return "outcome_failure" if name == WORKFLOWS[0] else None

    assert await scheduler.run(dispatch, active=lambda: True) == "outcome_failure"
    state = scheduler.state.read()
    result = state["workflows"][WORKFLOWS[0]]
    assert result["did_execute"]
    assert result["state_changed"]
    assert result["made_progress"]
    assert not result["evidence_gain"]
    assert not result["goal_progress"]
    assert result["learning_eligible"]
    assert result["wait_reason"] is None
    assert result["last_progress_at"] is None
    assert state["cursor"] == 1


@pytest.mark.asyncio
async def test_workflow_only_progress_preserves_last_evidence_timestamp(database: Database) -> None:
    now = datetime(2026, 8, 15, tzinfo=UTC)
    scheduler = FairScheduler(
        database, "one", clock=lambda: now.isoformat(), monotonic_clock=lambda: 0.0
    )
    outcome = WorkflowOutcome.legacy("world_observation_recorded")

    async def dispatch(name: str) -> WorkflowOutcome | None:
        return outcome if name == "world_acquisition" else None

    first = now.isoformat()
    for result in (outcome, WorkflowOutcome("legacy_step", made_progress=True)):
        outcome = result
        assert await scheduler.run(dispatch, active=lambda: True) == outcome.reason
        record = scheduler.state.read()["workflows"]["world_acquisition"]
        assert record["last_finished_at"] == now.isoformat()
        assert record["last_progress_at"] == first
        now += timedelta(minutes=1)


@pytest.mark.asyncio
async def test_schedule_state_reads_legacy_records_without_new_semantic_fields(
    database: Database,
) -> None:
    scheduler = FairScheduler(database, "one")

    async def dispatch(name: str) -> str | None:
        return "outcome_no_change" if name == WORKFLOWS[0] else None

    await scheduler.run(dispatch, active=lambda: True)
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT state_json FROM autonomy_schedule_state WHERE subject_id='one'"
        ).fetchone()
        from noyra.core.types import strict_json_loads

        state = strict_json_loads(row["state_json"])
        for record in state["workflows"].values():
            for field in (
                "state_changed",
                "evidence_gain",
                "goal_progress",
                "wait_reason",
                "learning_eligible",
            ):
                record.pop(field, None)
        state_json = canonical_json(state)
        connection.execute(
            "UPDATE autonomy_schedule_state SET state_json=?,state_hash=? WHERE subject_id='one'",
            (state_json, content_hash(state)),
        )

    loaded = scheduler.state.read()
    assert "state_changed" not in loaded["workflows"][WORKFLOWS[0]]


@pytest.mark.asyncio
async def test_world_service_and_two_projects_remain_bounded_for_72_virtual_hours(
    database: Database,
) -> None:
    mono = [0.0]
    now = [datetime(2026, 8, 15, tzinfo=UTC)]
    scheduler = FairScheduler(
        database, "one", clock=lambda: now[0].isoformat(), monotonic_clock=lambda: mono[0]
    )
    seen: dict[str, list[float]] = {n: [] for n in WORKFLOWS}
    projects = []

    async def dispatch(name: str) -> WorkflowOutcome:
        seen[name].append(mono[0])
        target = None
        if name.startswith("project_"):
            target = scheduler.next_target(name, ["project-b", "project-a"])
            projects.append((name, target))
        if name == "world_acquisition":
            return WorkflowOutcome("world_fetch_failed", target_id="permanent-failure")
        return WorkflowOutcome(
            "fixture_committed", did_execute=True, made_progress=True, target_id=target
        )

    for tick in range(72 * 12):
        if tick % 29 == 0:
            scheduler = FairScheduler(
                database, "one", clock=lambda: now[0].isoformat(), monotonic_clock=lambda: mono[0]
            )
        await scheduler.run(dispatch, active=lambda: True)
        now[0] += timedelta(minutes=5)
        mono[0] += 300
    assert all(len(times) > 40 for times in seen.values())
    for times in seen.values():
        assert max(b - a for a, b in pairwise(times)) <= len(WORKFLOWS) * 300
    for name in ("project_execution", "project_review"):
        targets = [target for n, target in projects if n == name]
        assert set(targets) == {"project-a", "project-b"}
        assert all(a != b for a, b in pairwise(targets))


@pytest.mark.asyncio
async def test_state_exception_moves_cursor_and_has_persistent_backoff(database: Database) -> None:
    scheduler = FairScheduler(database, "one")

    async def failed(name: str) -> None:
        raise ValueError("private exception must not be serialized")

    with pytest.raises(ValueError):
        await scheduler.run(failed, active=lambda: True)
    state = scheduler.state.read()
    assert state["cursor"] == 1
    assert state["workflows"][WORKFLOWS[0]]["reason"] == "workflow_exception_valueerror"
    assert "private exception" not in str(state)


@pytest.mark.asyncio
async def test_runtime_pause_and_invalid_lease_never_dispatch_remaining_work(
    tmp_path: Path,
) -> None:
    kernel = SubjectKernel(tmp_path / "lease.sqlite3", "one", content_hash("lease"))
    kernel.boot()
    kernel.orient()
    kernel.activate()
    scheduler = FairScheduler(kernel.database, "one")
    lease = kernel.admission.begin("fixture")
    visited = []

    async def dispatch(name: str) -> WorkflowOutcome:
        visited.append(name)
        kernel.admission.invalidate(closed=True)
        return WorkflowOutcome("fixture_committed", made_progress=True)

    try:
        with bind_lease(lease), pytest.raises(OperationInvalidated):
            await scheduler.run(dispatch, active=lambda: True)
        assert visited == [WORKFLOWS[0]]
        assert scheduler.state.read()["cursor"] == 1
    finally:
        kernel.admission.finish(lease)
        kernel.close()


def test_cooldown_uses_monotonic_elapsed_and_restart_utc_remaining() -> None:
    mono = [100.0]
    cooldown = CooldownClock(lambda: mono[0], capacity=2)
    assert not cooldown.ready("one", "stable", 60)
    mono[0] += 20
    assert not cooldown.ready("one", "stable", 100000)  # rollback cannot extend anchored wait
    mono[0] += 41
    assert cooldown.ready("one", "stable", 100000)
    restarted = CooldownClock(lambda: mono[0])
    assert not restarted.ready("one", "stable", 20)
    mono[0] += 21
    assert restarted.ready("one", "stable", -1)


def test_schema111_upgrade_keeps_historical_rows_and_scheduler_scope(tmp_path: Path) -> None:
    with patch("noyra.core.database.CURRENT_SCHEMA_VERSION", 111):
        old = Database(tmp_path / "old.sqlite3", strict_schema_contract=True)
        IdentityStore(old).ensure("one", content_hash("old"))
    with old.connection() as c:
        before = tuple(c.execute("SELECT * FROM subject_identity").fetchone())
    upgraded = Database(old.path, strict_schema_contract=True)
    upgraded.assert_schema_contract()
    with upgraded.connection() as c:
        assert tuple(c.execute("SELECT * FROM subject_identity").fetchone()) == before
        assert c.execute("SELECT COUNT(*) FROM autonomy_schedule_state").fetchone()[0] == 0
    state = ScheduleState(upgraded, "one")
    state.begin("2026-08-15T00:00:00+00:00")
    with upgraded.transaction() as c:
        c.execute("UPDATE autonomy_schedule_state SET state_hash=?", ("0" * 64,))
    with pytest.raises(IntegrityError):
        state.read()


def test_wall_clock_rollback_cannot_reopen_a_previous_model_budget_day(database: Database) -> None:
    ledger = ModelLedger(database)
    call, _ = ledger.prepare_call(
        "one", "fake", "fixture", "fixture", content_hash("request"), "one"
    )
    ledger.authorize_attempt(
        call.call_id,
        BudgetLimits(100, 1000, 1000, 1000),
        reserved_input_tokens=10,
        reserved_output_tokens=10,
        reserved_cost_microusd=0,
        budget_day="2026-08-16",
    )
    call, _ = ledger.prepare_call("one", "fake", "fixture", "fixture", content_hash("two"), "two")
    with pytest.raises(BudgetExhaustedError, match="model_budget_clock_wait"):
        ledger.authorize_attempt(
            call.call_id,
            BudgetLimits(100, 1000, 1000, 1000),
            reserved_input_tokens=10,
            reserved_output_tokens=10,
            reserved_cost_microusd=0,
            budget_day="2026-08-15",
        )
    assert ledger.attempts(call.call_id) == []


@pytest.mark.asyncio
async def test_model_attempt_without_progress_ends_turn_before_another_dispatch(
    database: Database,
) -> None:
    visited = []
    scheduler = FairScheduler(database, "one")

    async def dispatch(name: str) -> str:
        visited.append(name)
        ledger = ModelLedger(database)
        call, _ = ledger.prepare_call(
            "one", "fake", "fixture", "fixture", content_hash("fixture"), "paid"
        )
        ledger.authorize_attempt(
            call.call_id,
            BudgetLimits(100, 1000, 1000, 1000),
            reserved_input_tokens=10,
            reserved_output_tokens=10,
            reserved_cost_microusd=0,
        )
        return "fixture_model_failed"

    assert await scheduler.run(dispatch, active=lambda: True) == "fixture_model_failed"
    assert visited == [WORKFLOWS[0]]
    row = scheduler.state.read()["workflows"][WORKFLOWS[0]]
    assert row["did_execute"] and not row["made_progress"]


@pytest.mark.asyncio
async def test_inactive_runtime_does_not_even_advance_scheduler_cursor(database: Database) -> None:
    from unittest.mock import AsyncMock

    scheduler = FairScheduler(database, "one")
    dispatch = AsyncMock()
    assert await scheduler.run(dispatch, active=lambda: False) == "cognition_inactive"
    dispatch.assert_not_awaited()
    assert scheduler.state.read()["turn"] == 0


@pytest.mark.asyncio
async def test_checkpoint_after_dispatch_does_not_preempt_inflight_work(database: Database) -> None:
    from unittest.mock import AsyncMock

    mono = [0.0]
    scheduler = FairScheduler(database, "one", monotonic_clock=lambda: mono[0])
    started = asyncio.Event()
    release = asyncio.Event()

    async def dispatch(name: str) -> WorkflowOutcome:
        started.set()
        await release.wait()
        return WorkflowOutcome("fixture_committed", did_execute=True, made_progress=True)

    task = asyncio.create_task(scheduler.run(dispatch, active=lambda: True))
    await started.wait()
    mono[0] = 1000
    await asyncio.sleep(0)
    assert not task.done()
    duplicate = AsyncMock()
    assert await scheduler.run(duplicate, active=lambda: True) == "scheduler_in_progress"
    duplicate.assert_not_awaited()
    release.set()
    assert await task == "fixture_committed"


@pytest.mark.asyncio
async def test_export_preserves_owned_scheduler_state_without_other_subject(
    database: Database,
) -> None:
    import json
    from io import BytesIO
    from zipfile import ZipFile

    from noyra.core.runtime_export import RuntimeLogExporter

    async def idle(name: str) -> None:
        return None

    for subject in ("one", "two"):
        await FairScheduler(database, subject).run(idle, active=lambda: True)
    artifact = RuntimeLogExporter(database).export("one", actor="fixture-operator")
    with ZipFile(BytesIO(artifact.content)) as archive:
        rows = [
            json.loads(row)
            for row in archive.read("tables/autonomy_schedule_state.jsonl").splitlines()
        ]
    assert len(rows) == 1 and rows[0]["subject_id"] == "one"


@pytest.mark.asyncio
async def test_control_semantics_tampering_is_rejected_even_with_rehashed_json(
    database: Database,
) -> None:
    from noyra.core.types import canonical_json

    scheduler = FairScheduler(database, "one")

    async def idle(name: str) -> None:
        return None

    await scheduler.run(idle, active=lambda: True)
    state = scheduler.state.read()
    state["workflows"][WORKFLOWS[0]]["considerations"] = True
    with database.transaction() as c:
        c.execute(
            "UPDATE autonomy_schedule_state SET state_json=?,state_hash=? WHERE subject_id='one'",
            (canonical_json(state), content_hash(state)),
        )
    with pytest.raises(IntegrityError):
        scheduler.state.read()


@pytest.mark.asyncio
async def test_turn_budget_yields_between_callbacks_without_hiding_next_slot(
    database: Database,
) -> None:
    mono = [0.0]
    scheduler = FairScheduler(database, "one", monotonic_clock=lambda: mono[0])
    seen = []

    async def idle(name: str) -> None:
        seen.append(name)
        mono[0] += 5

    await scheduler.run(idle, active=lambda: True)
    await scheduler.run(idle, active=lambda: True)
    assert seen == list(WORKFLOWS[:2])


def test_rotation_hints_preserve_clock_lanes_and_subjects(database: Database) -> None:
    schedule = ScheduleState(database, "one")
    now = "2026-12-01T01:00:00+00:00"
    earlier = "2026-11-30T01:00:00+00:00"
    schedule.begin(now)
    before = schedule.read()
    first = [1, "", ""]
    schedule.save_rotation("world_rotation", None, first, earlier)
    schedule.save_rotation("world_rotation", None, [2, "", ""], earlier)
    advice = {"pins": [], "next": [now, "example"]}
    schedule.save_rotation("advice_rotation", None, advice, earlier)
    assert schedule.read() == {**before, "world_rotation": first, "advice_rotation": advice}
    schedule.finish({}, 2, now)
    reopened = ScheduleState(Database(database.path), "one").read()
    assert reopened["cursor"] == 2 and reopened["world_rotation"] == first
    assert reopened["advice_rotation"] == advice
    assert ScheduleState(database, "two").read() == ScheduleState.empty("two")
