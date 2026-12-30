"""Bounded, read-only operational samples; never used for admission or billing."""

from __future__ import annotations

import copy
import os
import shutil
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .cognitive_waits import terminal_wait_reason
from .delivery_state import delivery_attention_sample
from .errors import IntegrityError
from .evidence_capacity import evidence_capacity_status
from .fair_scheduling import ScheduleState
from .goal_evidence import ReviewHistory
from .goal_shadow import goal_shadow
from .recovery_budget import (
    RECOVERY_DAILY_ATTEMPTS,
    RECOVERY_DAILY_INPUT_TOKENS,
    RECOVERY_DAILY_OUTPUT_TOKENS,
    RECOVERY_HOURLY_ATTEMPTS,
    parse_time,
    read_recovery,
    recovery_high_water,
)

CALL_LIMIT = 100
ATTEMPT_LIMIT = 500
QUERY_SECONDS = 0.25
CACHE_SECONDS = 2.0
# Drive the join from the bounded call set so a subject with a long attempt history
# only looks up attempts for the selected calls.
_RECENT_MODEL_ATTEMPTS_QUERY = (
    "WITH selected_calls AS ("
    "SELECT call_id FROM model_calls WHERE subject_id=? "
    "ORDER BY created_at DESC,call_id DESC LIMIT ?) "
    "SELECT a.status,a.input_tokens,a.output_tokens,a.cost_microusd "
    "FROM selected_calls c CROSS JOIN model_attempts a ON c.call_id=a.call_id "
    "WHERE a.subject_id=? ORDER BY a.call_id,a.attempt_number LIMIT ?"
)
_UNKNOWN_EFFECT_QUERIES = (
    (
        "unknown_actions",
        "SELECT 1 FROM actions WHERE subject_id=? AND status='unknown' LIMIT 51",
    ),
    (
        "unknown_model_calls",
        "SELECT 1 FROM model_calls WHERE subject_id=? AND status='unknown' LIMIT 51",
    ),
    (
        "unknown_payments",
        "SELECT 1 FROM wallet_payment_executions WHERE subject_id=? AND status='unknown' LIMIT 51",
    ),
)


class ObservationBusy(RuntimeError):
    pass


def _unknown_effect_attention(connection: Any, subject_id: str) -> dict[str, dict[str, Any]]:
    """Read bounded unknown-effect counts through fixed, indexed SQL templates."""
    attention: dict[str, dict[str, Any]] = {}
    for name, query in _UNKNOWN_EFFECT_QUERIES:
        found = connection.execute(query, (subject_id,)).fetchall()
        attention[name] = {"count": min(50, len(found)), "more": len(found) > 50}
    return attention


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def loop_observation(
    row: dict[str, Any] | None, lifecycle: str | None, *, now: datetime, stale_after: float
) -> dict[str, Any]:
    last = _timestamp(None if row is None else row.get("last_successful_tick_at"))
    retry = _timestamp(None if row is None else row.get("next_retry_at"))
    started = _timestamp(None if row is None else row.get("last_tick_started_at"))
    age = None if last is None else (now - last).total_seconds()
    circuit = None if row is None else row.get("circuit_status")
    if lifecycle == "paused":
        reason = "paused"
    elif lifecycle in {"winding_down", "reflective_sleep", "deep_sleep", "waking"}:
        reason = "resting"
    elif lifecycle == "stopped":
        reason = "stopped"
    elif circuit in {"open", "half_open"}:
        reason = "cooling_down" if circuit == "open" else "recovering"
    elif row is None or age is None or age < 0 or lifecycle != "active" or circuit != "closed":
        reason = "insufficient_evidence"
    elif age > stale_after:
        reason = "tick_not_recent"
    else:
        reason = "recent_success"
    return {
        "reason_code": reason,
        "circuit_status": circuit if circuit in {"closed", "open", "half_open"} else None,
        "last_successful_tick_at": None if last is None else last.isoformat(),
        "last_success_age_seconds": None if age is None or age < 0 else round(age, 3),
        "last_tick_started_at": None if started is None else started.isoformat(),
        "last_tick_started_age_seconds": (
            None
            if started is None or (now - started).total_seconds() < 0
            else round((now - started).total_seconds(), 3)
        ),
        "next_retry_at": None if retry is None else retry.isoformat(),
        "consecutive_failures": None if row is None else int(row["consecutive_failures"]),
        "observation_threshold_seconds": stale_after,
    }


def autonomy_progress_observation(
    observation: dict[str, Any],
    *,
    now: datetime,
    minimum_free_bytes: int,
    process_started_at: datetime | None = None,
    safety_quarantined: bool = False,
    admission_accepting: bool = True,
    runtime_closed: bool = False,
    migration_fenced: bool = False,
    block_state: dict[str, Any] | None = None,
    stale_after: float = 180.0,
) -> dict[str, Any]:
    """Classify autonomous progress without turning planned sleep into failure."""
    lifecycle = observation.get("lifecycle")
    loop = observation.get("loop")
    loop = loop if isinstance(loop, dict) else {}
    sleep = observation.get("sleep")
    sleep = sleep if isinstance(sleep, dict) else {}
    capacity = observation.get("evidence_capacity")
    capacity = capacity if isinstance(capacity, dict) else {}
    resources = observation.get("resources")
    resources = resources if isinstance(resources, dict) else {}
    cognition = observation.get("cognition")
    cognition = cognition if isinstance(cognition, dict) else {}

    blockers: list[str] = []
    if safety_quarantined:
        blockers.append("safety_quarantine")
    if migration_fenced:
        blockers.append("migration_fenced")
    if runtime_closed:
        blockers.append("runtime_draining")
    if (
        lifecycle == "active"
        and not admission_accepting
        and not runtime_closed
        and not migration_fenced
    ):
        blockers.append("admission_closed")
    capacity_available = capacity.get("available") is True
    capacity_blocks_cognition = (
        capacity_available and capacity.get("blocks_cognition", capacity.get("blocked")) is True
    )

    free_bytes = resources.get("data_free_bytes")
    disk_pressure = type(free_bytes) is int and free_bytes < minimum_free_bytes
    observed_block = None
    if isinstance(block_state, dict):
        blocked_at = _timestamp(block_state.get("observed_at"))
        block_reason = block_state.get("reason_code")
        max_age = (
            180.0
            if block_reason in ("storage_pressure", "at_rest_boundary_unavailable")
            else max(stale_after, 180.0)
        )
        if blocked_at is not None and timedelta(0) <= now - blocked_at <= timedelta(
            seconds=max_age
        ):
            observed_block = block_reason
    if disk_pressure or observed_block == "storage_pressure":
        blockers.append("storage_pressure")
    if observed_block == "at_rest_boundary_unavailable":
        blockers.append("at_rest_boundary_unavailable")
    if capacity_blocks_cognition or observed_block == "evidence_capacity":
        blockers.append("evidence_capacity")

    reason = "unknown"
    next_action_at: str | None = None
    sleep_status = sleep.get("status")
    sleep_trigger = sleep.get("trigger_type")
    if observation.get("database_observation") != "ok":
        reason = "observation_unavailable"
    elif safety_quarantined:
        reason = "safety_quarantine"
    elif migration_fenced:
        reason = "migration_fenced"
    elif runtime_closed:
        reason = "runtime_draining"
    elif lifecycle == "paused":
        reason = "manual_pause"
    elif lifecycle in {"winding_down", "reflective_sleep", "deep_sleep", "waking"}:
        # Lifecycle and sleep-run rows are read from the same SQLite snapshot.
        # Do not call a sleep planned when that supporting record is missing or
        # disagrees with the lifecycle state; surface the gap as unknown instead.
        if sleep.get("available") is not True or sleep_status != lifecycle:
            reason = "sleep_evidence_unavailable"
        else:
            wake_at = _timestamp(sleep.get("wake_after"))
            next_action_at = None if wake_at is None else wake_at.isoformat()
            if lifecycle == "waking":
                reason = "waking"
            elif sleep_trigger == "budget":
                reason = "budget_wait"
            else:
                reason = "planned_sleep"
    elif lifecycle == "stopped":
        reason = "stopped"
    elif lifecycle != "active":
        reason = "starting"
    elif not admission_accepting:
        reason = "admission_closed"
    elif observed_block == "at_rest_boundary_unavailable":
        reason = "at_rest_boundary_unavailable"
    elif observed_block == "evidence_capacity":
        reason = "evidence_capacity"
    elif observed_block == "storage_pressure" or disk_pressure:
        reason = "storage_pressure"
    elif capacity_blocks_cognition:
        reason = "evidence_capacity"
    elif capacity.get("available") is not True:
        reason = "evidence_capacity_unavailable"
    elif loop.get("reason_code") == "cooling_down":
        reason = "loop_cooldown"
        next_action_at = loop.get("next_retry_at")
    elif loop.get("reason_code") == "recovering":
        reason = "loop_recovering"
    elif cognition.get("enabled") is False:
        reason = "cognition_disabled"
    elif loop.get("reason_code") == "recent_success":
        last_success = _timestamp(loop.get("last_successful_tick_at"))
        last_started = _timestamp(loop.get("last_tick_started_at"))
        if process_started_at is not None and (
            last_success is None or last_success < process_started_at
        ):
            reason = (
                "tick_unconfirmed"
                if last_started is not None
                and last_started >= process_started_at
                and loop.get("last_tick_started_age_seconds") is not None
                and loop["last_tick_started_age_seconds"] <= stale_after
                else "starting"
            )
        else:
            reason = "running"
    elif loop.get("reason_code") == "tick_not_recent":
        reason = (
            "tick_unconfirmed"
            if loop.get("pending_calls", 0)
            or (
                loop.get("last_tick_started_age_seconds") is not None
                and loop["last_tick_started_age_seconds"] <= stale_after
            )
            else "tick_stalled"
        )
    elif loop.get("reason_code") == "paused":
        reason = "manual_pause"
    elif loop.get("reason_code") == "stopped":
        reason = "stopped"
    elif loop.get("reason_code") == "insufficient_evidence":
        reason = "starting" if loop.get("last_successful_tick_at") is None else "unknown"

    recheck_interval = None
    if (
        reason in {"storage_pressure", "at_rest_boundary_unavailable"}
        and reason == observed_block
        and block_state is not None
        and loop.get("reason_code") not in {"cooling_down", "recovering"}
    ):
        interval = block_state.get("next_recheck_interval_seconds")
        if (
            isinstance(interval, (int, float))
            and not isinstance(interval, bool)
            and (1 <= interval <= 86_400)
        ):
            recheck_interval = float(interval)

    return {
        "status": {
            "running": "running",
            "planned_sleep": "planned_sleep",
            "budget_wait": "waiting",
            "waking": "waking",
            "loop_cooldown": "waiting",
            "loop_recovering": "recovering",
            "storage_pressure": "blocked",
            "at_rest_boundary_unavailable": "blocked",
            "evidence_capacity": "blocked",
            "safety_quarantine": "blocked",
            "migration_fenced": "blocked",
            "runtime_draining": "stopping",
            "admission_closed": "blocked",
            "manual_pause": "paused",
            "stopped": "stopped",
            "cognition_disabled": "disabled",
            "tick_unconfirmed": "unconfirmed",
            "tick_stalled": "stalled",
            "evidence_capacity_unavailable": "unknown",
            "sleep_evidence_unavailable": "unknown",
            "observation_unavailable": "unknown",
            "starting": "starting",
            "unknown": "unknown",
        }[reason],
        "reason_code": reason,
        "lifecycle": lifecycle if isinstance(lifecycle, str) else None,
        "observed_at": now.isoformat(),
        "last_successful_tick_at": loop.get("last_successful_tick_at"),
        "last_success_age_seconds": loop.get("last_success_age_seconds"),
        "next_action_at": next_action_at,
        "next_recheck_interval_seconds": recheck_interval,
        "blockers": list(dict.fromkeys(blockers)),
        "evidence_capacity": {
            "available": capacity_available,
            "blocked": capacity.get("blocked") if capacity_available else None,
            "blocks_cognition": capacity_blocks_cognition if capacity_available else None,
            "blocks_embedding": capacity.get("blocks_embedding") if capacity_available else None,
            "blocking_tables": capacity.get("blocking_tables", []),
            "core_warning_threshold_percent": (
                capacity.get("core_warning_threshold_percent") if capacity_available else None
            ),
            "core_near_limit": capacity.get("core_near_limit") if capacity_available else None,
        },
        "storage": {
            "free_bytes": free_bytes if type(free_bytes) is int else None,
            "minimum_free_bytes": minimum_free_bytes,
        },
        "scope": "bounded_local_observation_not_admission_or_provider_probe",
    }


def resource_observation(data: Path, database: Path) -> dict[str, Any]:
    # No directory walks, integrity scans, subprocesses, sockets, or secret reads.
    result: dict[str, Any] = {
        "rss_bytes": None,
        "data_free_bytes": None,
        "data_total_bytes": None,
        "database_bytes": None,
        "wal_bytes": None,
    }
    if os.name == "posix":
        try:
            with Path("/proc/self/statm").open(encoding="ascii") as stream:
                fields = stream.read(1024).split()
            sysconf = getattr(os, "sysconf", None)
            if sysconf is not None:
                result["rss_bytes"] = int(fields[1]) * sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            pass
    try:
        usage = shutil.disk_usage(data)
        result.update(data_free_bytes=usage.free, data_total_bytes=usage.total)
    except OSError:
        pass
    for key, path in (
        ("database_bytes", database),
        ("wal_bytes", database.with_name(database.name + "-wal")),
    ):
        try:
            result[key] = path.stat().st_size
        except FileNotFoundError:
            # Missing DB is unknown, not a healthy zero-byte database.
            result[key] = 0 if key == "wal_bytes" else None
        except OSError:
            pass
    return result


def _queue_sample(
    db: sqlite3.Connection, subject: str, now: datetime, deadline: float
) -> dict[str, Any]:
    """Conservative routed-ledger sample, never a dispatch or billing decision."""
    from noyra.cognition.epistemic import _TEMPORARY_ERRORS
    from noyra.cognition.epistemic_rounds import PREFIX
    from noyra.model.request_identity import UNRUNNABLE_BUSINESS_CALL_SQL

    from .types import content_hash

    limit = 32
    stage = db.execute(
        "SELECT status FROM genesis_runs WHERE subject_id=? AND status!='failed'", (subject,)
    ).fetchone()
    phase = stage[0] if stage else "none"
    if phase not in {
        "none",
        "created",
        "observing",
        "interpreting",
        "forecasting",
        "goal_seeding",
        "ready_for_sleep",
        "complete",
    }:
        raise ValueError("invalid genesis phase")
    result: dict[str, Any] = {"status": "ok", "limit": limit, "phase": phase}
    # Inspect only metadata. Never project a purpose, source, response or identifier.
    for lane in ("world", "review"):
        world = lane == "world"
        if world:
            rows = db.execute(
                "SELECT o.observation_id,o.source_id,e.event_id FROM observations o "
                "LEFT JOIN events e ON e.event_id='evt_world_deferred_'||o.observation_id "
                "AND e.subject_id=o.subject_id AND e.event_type='world_commit_deferred' "
                "WHERE o.subject_id=? AND o.status='new' "
                "ORDER BY o.fetched_at,o.observation_id LIMIT ?",
                (subject, limit + 1),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT o.observation_id,NULL,NULL FROM observations o WHERE o.subject_id=? "
                "AND o.status='analyzed' AND NOT EXISTS (SELECT 1 FROM epistemic_review_runs r "
                "WHERE r.subject_id=o.subject_id AND r.trigger_observation_id=o.observation_id "
                "AND r.status IN ('committed','no_change','rejected')) AND NOT EXISTS "
                "(SELECT 1 FROM events e WHERE e.event_id=?||o.observation_id "
                "AND e.subject_id=o.subject_id AND e.event_type='epistemic_round_closed') "
                "ORDER BY o.fetched_at,o.observation_id LIMIT ?",
                (subject, PREFIX + content_hash(subject) + ":", limit + 1),
            ).fetchall()
        counts = dict.fromkeys(
            ("candidate", "blocked", "cooling", "deferred", "dependent", "successful"), 0
        )
        held = set()
        for identifier, source, marker in rows[:limit]:
            if time.monotonic() >= deadline:
                raise TimeoutError
            purpose = ("world_cognition:" if world else "epistemic_review:") + identifier
            calls = db.execute(
                f"SELECT c.status,c.error_code,c.completed_at,{UNRUNNABLE_BUSINESS_CALL_SQL} "
                "OR EXISTS (SELECT 1 FROM model_attempts a WHERE a.call_id=c.call_id "
                "AND a.status IN ('authorized','executing')) FROM model_calls c "
                "WHERE c.subject_id=:subject AND c.purpose=:purpose "
                "ORDER BY c.rowid DESC LIMIT 101",
                {"subject": subject, "purpose": purpose, "require_prepared_authorization": 1},
            ).fetchall()
            if len(calls) > 100:
                raise ValueError("incomplete ledger sample")
            successes = sum(c[0] == "succeeded" for c in calls)
            prepared = sum(c[0] == "prepared" for c in calls)
            counts["successful"] += int(successes > 0)
            if source in held:
                reason = "dependent"
            elif marker:
                held.add(source)
                reason = "deferred"
            elif any(c[3] for c in calls) or successes > 1 or prepared > 1:
                reason = "blocked"
            else:
                reason = "candidate"
                if calls and not successes and not prepared:
                    if world:
                        denied = max(
                            (
                                parse_time(c[2])
                                for c in calls
                                if c[0] == "failed"
                                and c[1]
                                in {
                                    "budget_exhausted",
                                    "model_budget_clock_wait",
                                    "cost_only_pricing_unknown",
                                }
                            ),
                            default=None,
                        )
                        if (
                            denied
                            and denied.date() == now.date()
                            and now < denied + timedelta(seconds=300)
                        ):
                            reason = "cooling"
                    elif (
                        calls[0][1] in _TEMPORARY_ERRORS
                        and all(c[0] == "failed" for c in calls)
                        and now < parse_time(calls[0][2]) + timedelta(seconds=60)
                    ):
                        reason = "cooling"
            counts[reason] += 1
        result[lane] = {**counts, "records": min(len(rows), limit), "truncated": len(rows) > limit}
    last = db.execute(
        "SELECT MAX(t.created_at) FROM events e JOIN observations o "
        "ON o.observation_id=substr(e.event_id,length('evt_world_deferred_')+1) "
        "AND o.subject_id=e.subject_id JOIN observation_status_transitions t "
        "ON t.observation_id=o.observation_id AND t.to_status='analyzed' "
        "WHERE e.subject_id=? AND e.event_type='world_commit_deferred' "
        "AND e.event_id='evt_world_deferred_'||o.observation_id AND o.status='analyzed'",
        (subject,),
    ).fetchone()[0]
    result["last_recovered_at"] = parse_time(last).isoformat() if last is not None else None
    if time.monotonic() >= deadline:
        raise TimeoutError
    return result


class RuntimeObserver:
    """Coalesce display samples, with bounded lock wait, rows, SQL work and TTL."""

    def __init__(
        self,
        database: Path,
        data: Path,
        subject_id: str,
        *,
        minimum_free_bytes: int = 500_000_000,
    ) -> None:
        self.database = database
        self.data = data
        self.subject_id = subject_id
        self.minimum_free_bytes = max(1, minimum_free_bytes)
        self.process_started_at = datetime.now(UTC)
        self._lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_at = 0.0
        self._revision = object()
        self._cached_revision: object | None = None
        self._review_history = ReviewHistory()
        self._review_file: tuple[int, int] | None = None

    def invalidate(self) -> None:
        # The scheduler must not wait for a reader to finish collecting.
        self._revision = object()

    def snapshot(self, *, cognition_enabled: bool, interval_seconds: float) -> dict[str, Any]:
        if not self._lock.acquire(timeout=0.05):
            raise ObservationBusy("runtime_observation_busy")
        try:
            # Capture the revision before collection so an invalidation during
            # collection still forces the next reader to take a fresh sample.
            revision = self._revision
            if (
                self._cached is None
                or self._cached_revision is not revision
                or time.monotonic() - self._cached_at >= CACHE_SECONDS
            ):
                self._cached = self._collect(cognition_enabled, interval_seconds)
                self._cached_at = time.monotonic()
                self._cached_revision = revision
            result = copy.deepcopy(self._cached)
            result["cache_age_seconds"] = round(time.monotonic() - self._cached_at, 3)
            return result
        finally:
            self._lock.release()

    def _collect(self, cognition_enabled: bool, interval_seconds: float) -> dict[str, Any]:
        started = time.monotonic()
        now = datetime.now(UTC)
        result: dict[str, Any] = {
            "format": "noyra-runtime-observation/v1",
            "observed_at": now.isoformat(),
            "scope": "local_observation_not_readiness_or_provider_probe",
            "cognition": {"enabled": cognition_enabled},
            "database_observation": "unavailable",
            "lifecycle": None,
            "loop": None,
            "goal_shadow": {"status": "unavailable"},
            "model_sample": None,
            "waiting_sample": None,
            "queue_sample": {"status": "unavailable"},
            "exploration": {"status": "unavailable"},
            "research_trend": {"status": "unavailable"},
            "inquiry_quality": {"status": "unavailable"},
            "growth": None,
            "attention": None,
            "sleep": {"available": False},
            "evidence_capacity": {"available": False, "blocked": None, "blocking_tables": []},
            "resources": resource_observation(self.data, self.database),
        }
        connection = None
        try:
            connection = sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=0.1)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + QUERY_SECONDS
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
            connection.execute("BEGIN")
            state = connection.execute(
                "SELECT state FROM runtime_state WHERE subject_id=?", (self.subject_id,)
            ).fetchone()
            row = connection.execute(
                "SELECT * FROM autonomy_loop_state WHERE subject_id=?", (self.subject_id,)
            ).fetchone()
            try:
                sleep_row = connection.execute(
                    "SELECT status,trigger_type,wake_after,started_at FROM sleep_runs "
                    "WHERE subject_id=? AND status NOT IN ('complete','failed') "
                    "ORDER BY rowid DESC LIMIT 1",
                    (self.subject_id,),
                ).fetchone()
                if sleep_row is not None:
                    result["sleep"] = {"available": True, **dict(sleep_row)}
            except sqlite3.Error:
                pass
            try:
                capacity = evidence_capacity_status(connection, self.subject_id)
                result["evidence_capacity"] = {
                    "available": True,
                    "blocked": capacity["blocked"],
                    "blocking_tables": capacity["blocking_tables"],
                    "blocks_cognition": capacity["blocks_cognition"],
                    "blocks_embedding": capacity["blocks_embedding"],
                    "limit_per_table": capacity["limit_per_table"],
                    "core_warning_threshold_percent": capacity["core_warning_threshold_percent"],
                    "core_near_limit": capacity["core_near_limit"],
                }
            except (sqlite3.Error, IntegrityError, ValueError):
                # Unknown counters are not interpreted as free capacity.
                pass
            recovery = None
            schedule: dict[str, Any] | None = None
            project_rows: list[Any] = []
            project_waits: list[dict[str, Any]] = []
            polls: list[Any] = []
            autonomy_observation = "ok"
            try:
                from .integrity_watchdog import read_watchdog

                watchdog = read_watchdog(connection, self.subject_id)
                recovery = read_recovery(connection, self.subject_id)
                try:
                    schedule = ScheduleState.read_connection(connection, self.subject_id)
                    schedule.pop("world_rotation", None)
                    schedule.pop("advice_rotation", None)
                except sqlite3.OperationalError:
                    # A pre-upgrade observation can still show valid A0 data;
                    # missing scheduling evidence is explicitly unknown.
                    schedule = None
                project_rows = connection.execute(
                    "SELECT p.project_id,p.status,p.current_revision,p.current_phase_id,"
                    "p.updated_at,"
                    "e.status AS execution_status,e.completed_at AS execution_completed_at "
                    "FROM autonomous_projects p LEFT JOIN autonomous_project_phases ph "
                    "ON ph.phase_id=p.current_phase_id AND ph.project_id=p.project_id "
                    "AND ph.subject_id=p.subject_id LEFT JOIN autonomous_project_executions e "
                    "ON e.subject_id=p.subject_id AND e.project_id=p.project_id "
                    "AND e.execution_key=p.project_id||':'||ph.phase_id||':'||ph.attempt_count "
                    "WHERE p.subject_id=? AND p.status IN ('active','planned','blocked','paused') "
                    "ORDER BY p.updated_at,p.project_id LIMIT 9",
                    (self.subject_id,),
                ).fetchall()
                from noyra.autonomy.workflow import DurableWorkflowStore
                from noyra.core.types import content_hash

                project_waits = []
                for project in project_rows[:8]:
                    control_key = "project-review-control:" + content_hash(
                        {
                            "subject": self.subject_id,
                            "project": project["project_id"],
                            "revision": project["current_revision"],
                        }
                    )
                    checkpoint = connection.execute(
                        "SELECT * FROM workflow_checkpoints WHERE workflow_id=? "
                        "ORDER BY checkpoint_version DESC LIMIT 1",
                        (control_key,),
                    ).fetchone()
                    control = (
                        None if checkpoint is None else DurableWorkflowStore._from_row(checkpoint)
                    )
                    project_waits.append(
                        {
                            "project_id": project["project_id"],
                            "status": project["status"],
                            "updated_at": project["updated_at"],
                            "execution_status": project["execution_status"],
                            "execution_completed_at": project["execution_completed_at"],
                            "reason": None if control is None else control.state.get("reason"),
                            "next_due_at": None
                            if control is None
                            else control.state.get("next_due_at"),
                        }
                    )
                polls = connection.execute(
                    "SELECT source_id,last_attempt_at,last_success_at,last_change_at,"
                    "outcome,checks,"
                    "unchanged_checks FROM world_poll_state WHERE subject_id=? "
                    "ORDER BY last_attempt_at DESC LIMIT 9",
                    (self.subject_id,),
                ).fetchall()
            except (sqlite3.OperationalError, IntegrityError) as error:
                autonomy_observation = (
                    "invalid_control_evidence"
                    if isinstance(error, IntegrityError)
                    else "unavailable"
                )
                recovery, project_rows, project_waits, polls = None, [], [], []
                watchdog = None
                schedule = None
            calls = connection.execute(
                "SELECT call_id,status,usage_estimated,created_at,completed_at,resource_group_id,"
                "resource_pool,model,purpose,error_code FROM model_calls "
                "WHERE subject_id=? ORDER BY created_at DESC,call_id DESC LIMIT ?",
                (self.subject_id, CALL_LIMIT + 1),
            ).fetchall()
            attempts = []
            if calls:
                attempts = connection.execute(
                    _RECENT_MODEL_ATTEMPTS_QUERY,
                    (self.subject_id, CALL_LIMIT, self.subject_id, ATTEMPT_LIMIT + 1),
                ).fetchall()
            attention = _unknown_effect_attention(connection, self.subject_id)
            attention["unresolved_deliveries"] = delivery_attention_sample(
                connection, self.subject_id
            )
            # Resolve each status through the versioned subject/status/time index.
            # Sorting the full wait history by rowid forced a temporary B-tree
            # even though this is only a latest-record display sample.
            waits_by_status = []
            for wait_status in ("waiting", "cancelled"):
                waits_by_status.extend(
                    connection.execute(
                        "SELECT task_id,purpose,status,first_waited_at "
                        "FROM waiting_cognitive_tasks WHERE subject_id=? AND status=? "
                        "ORDER BY first_waited_at DESC,task_id DESC LIMIT ?",
                        (self.subject_id, wait_status, CALL_LIMIT + 1),
                    ).fetchall()
                )
            waits = sorted(
                waits_by_status,
                key=lambda item: (str(item["first_waited_at"]), str(item["task_id"])),
                reverse=True,
            )[: CALL_LIMIT + 1]
            waiting_sample: dict[str, Any] = {
                "scope": "latest_wait_records_not_total",
                "record_limit": CALL_LIMIT,
                "records": min(len(waits), CALL_LIMIT),
                "truncated": len(waits) > CALL_LIMIT,
                "active": 0,
                "terminal_parent": 0,
                "cancelled": 0,
                "missing_parent": 0,
            }
            for wait in waits[:CALL_LIMIT]:
                if wait["status"] == "cancelled":
                    waiting_sample["cancelled"] += 1
                elif terminal_wait_reason(connection, self.subject_id, wait["purpose"]) is not None:
                    waiting_sample["terminal_parent"] += 1
                else:
                    waiting_sample["active"] += 1
                    kind, _, parent_id = wait["purpose"].partition(":")
                    parent = None
                    if kind == "sleep_reflection":
                        parent = connection.execute(
                            "SELECT 1 FROM sleep_runs WHERE subject_id=? AND sleep_id=?",
                            (self.subject_id, parent_id),
                        ).fetchone()
                    elif kind == "world_cognition":
                        parent = connection.execute(
                            "SELECT 1 FROM observations WHERE subject_id=? AND observation_id=?",
                            (self.subject_id, parent_id),
                        ).fetchone()
                    if kind in {"sleep_reflection", "world_cognition"} and parent is None:
                        waiting_sample["missing_parent"] += 1
            selected = calls[:CALL_LIMIT]
            by_resource: dict[tuple[str | None, str, str], dict[str, Any]] = {}
            unknown_reasons: dict[str, int] = {}
            for call in selected:
                key = (call["resource_group_id"], call["resource_pool"], call["model"])
                group = by_resource.setdefault(
                    key,
                    {
                        "resource_id": key[0],
                        "pool": key[1],
                        "model": key[2],
                        "calls": 0,
                        "succeeded": 0,
                        "failed": 0,
                        "unknown": 0,
                        "pending": 0,
                        "operator_tests": 0,
                    },
                )
                group["calls"] += 1
                if call["status"] in {"succeeded", "failed", "unknown"}:
                    group[call["status"]] += 1
                elif call["status"] in {"prepared", "executing"}:
                    group["pending"] += 1
                if call["purpose"].startswith("operator_model_test:"):
                    group["operator_tests"] += 1
                if call["status"] == "unknown":
                    code = call["error_code"]
                    if code not in {
                        "provider_outcome_unknown",
                        "provider_http_502",
                        "provider_http_503",
                        "provider_http_504",
                        "provider_timeout",
                        "provider_transport_timeout",
                    }:
                        code = "other_or_unclassified"
                    unknown_reasons[code] = unknown_reasons.get(code, 0) + 1

            bounded_attempts = attempts[:ATTEMPT_LIMIT]
            times = [_timestamp(call["created_at"]) for call in selected]
            timestamps = [value for value in times if value is not None]
            durations = []
            for call in selected:
                begin = _timestamp(call["created_at"])
                finish = _timestamp(call["completed_at"])
                if begin is not None and finish is not None and finish >= begin:
                    durations.append(round((finish - begin).total_seconds() * 1000, 3))
            durations.sort()
            lifecycle = None if state is None else str(state["state"])
            recovery_window_end = (
                now if recovery is None else max(now, recovery_high_water(recovery))
            )
            result.update(
                {
                    "database_observation": "ok",
                    "autonomy_observation": autonomy_observation,
                    "integrity_watchdog": {"status": "unavailable"}
                    if autonomy_observation != "ok"
                    else {"status": "not_triggered"}
                    if watchdog is None
                    else {
                        **watchdog,
                        "persisted": True,
                        "status": "ok"
                        if not watchdog["consecutive_failures"]
                        else "escalated"
                        if watchdog["escalated"]
                        else "backoff",
                    },
                    "workflow_schedule": schedule,
                    "autonomy_recovery": None
                    if recovery is None
                    else {
                        "active": recovery["active"],
                        "reason": recovery["reason"],
                        "started_at": recovery["started_at"],
                        "stable_since": recovery.get("stable_since"),
                        "last_health_evaluated_at": recovery.get("last_health_evaluated_at"),
                        "clock_status": recovery.get("clock_status", "normal"),
                        "clock_high_water_at": recovery_high_water(recovery).isoformat(),
                        "observed_at": recovery.get("observed_at"),
                        "exit_conditions": recovery.get("exit_conditions", []),
                        "reserved_attempts_rolling_day": sum(
                            recovery_window_end - timedelta(days=1)
                            < parse_time(r["reserved_at"])
                            <= recovery_window_end
                            for r in recovery["reservations"]
                        ),
                        "temporary_limits": {
                            "hourly_attempts": RECOVERY_HOURLY_ATTEMPTS,
                            "rolling_day_attempts": RECOVERY_DAILY_ATTEMPTS,
                            "rolling_day_input_tokens": RECOVERY_DAILY_INPUT_TOKENS,
                            "rolling_day_output_tokens": RECOVERY_DAILY_OUTPUT_TOKENS,
                        },
                        "reservation_scope": "conservative_recovery_reservations_not_billing",
                    },
                    "project_coordination": {
                        "records": project_waits,
                        "truncated": len(project_rows) > 8,
                    },
                    "world_poll_sample": {
                        "records": [dict(p) for p in polls[:8]],
                        "truncated": len(polls) > 8,
                    },
                    "attention": attention,
                    "lifecycle": lifecycle,
                    "loop": loop_observation(
                        None if row is None else dict(row),
                        lifecycle,
                        now=now,
                        stale_after=max(180.0, interval_seconds * 3),
                    ),
                    "waiting_sample": waiting_sample,
                    "model_sample": {
                        "by_resource": list(by_resource.values()),
                        "unknown_call_reasons": unknown_reasons,
                        "pending_calls": sum(
                            call["status"] in {"prepared", "executing"} for call in selected
                        ),
                        "operator_test_calls": sum(
                            call["purpose"].startswith("operator_model_test:") for call in selected
                        ),
                        "scope": "latest_calls_not_daily_total",
                        "call_limit": CALL_LIMIT,
                        "attempt_limit": ATTEMPT_LIMIT,
                        "calls": len(selected),
                        "calls_truncated": len(calls) > CALL_LIMIT,
                        "attempts": len(bounded_attempts),
                        "attempts_truncated": len(attempts) > ATTEMPT_LIMIT,
                        "call_elapsed_samples": len(durations),
                        "call_elapsed_ms_p50": durations[(len(durations) - 1) // 2]
                        if durations
                        else None,
                        "call_elapsed_ms_p95": durations[
                            max(0, (95 * len(durations) + 99) // 100 - 1)
                        ]
                        if durations
                        else None,
                        "succeeded_calls": sum(call["status"] == "succeeded" for call in selected),
                        "failed_calls": sum(call["status"] == "failed" for call in selected),
                        "unknown_calls": sum(call["status"] == "unknown" for call in selected),
                        "estimated_calls": sum(bool(call["usage_estimated"]) for call in selected),
                        "known_cost_microusd": str(
                            sum(int(a["cost_microusd"] or 0) for a in bounded_attempts)
                        ),
                        "missing_cost_attempts": sum(
                            a["cost_microusd"] is None for a in bounded_attempts
                        ),
                        "input_tokens": sum(int(a["input_tokens"] or 0) for a in bounded_attempts),
                        "output_tokens": sum(
                            int(a["output_tokens"] or 0) for a in bounded_attempts
                        ),
                        "since": min(timestamps).isoformat() if timestamps else None,
                        "until": max(timestamps).isoformat() if timestamps else None,
                    },
                }
            )
            loop = result.get("loop")
            model_sample = result.get("model_sample")
            if isinstance(loop, dict) and isinstance(model_sample, dict):
                loop["pending_calls"] = model_sample["pending_calls"]
            # Give growth an independent slice before optional diagnostics. Do
            # not extend the query deadline or displace required health checks.
            if time.monotonic() < deadline and connection.in_transaction:
                from noyra.cognition.growth import growth_snapshot

                try:
                    result["growth"] = growth_snapshot(
                        connection,
                        self.subject_id,
                        now,
                        min(deadline, time.monotonic() + QUERY_SECONDS * 0.4),
                        manage_progress=True,
                    )
                finally:
                    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
            # Optional, last and within the original query budget. Missing legacy
            # tables, invalid receipts or timeouts must not erase loop health.
            try:
                stat = self.database.stat()
                identity = (stat.st_dev, stat.st_ino)
                if identity != self._review_file:
                    self._review_history.reset()
                    self._review_file = identity
                result["goal_shadow"] = goal_shadow(
                    connection, self.subject_id, deadline=deadline, history=self._review_history
                )
            except (
                sqlite3.Error,
                OSError,
                KeyError,
                TypeError,
                ValueError,
                OverflowError,
                RecursionError,
            ):
                result["goal_shadow"] = {"status": "unavailable"}
            try:
                if time.monotonic() < deadline and connection.in_transaction:
                    result["queue_sample"] = _queue_sample(
                        connection, self.subject_id, now, deadline
                    )
            except (
                sqlite3.Error,
                IntegrityError,
                ValueError,
                TypeError,
                OverflowError,
                TimeoutError,
            ):
                pass  # Preserve loop health and leave optional counters unavailable.
            try:
                if time.monotonic() < deadline and connection.in_transaction:
                    from noyra.cognition.exploration_trace import exploration_trace

                    history = (
                        self._review_history
                        if result["goal_shadow"].get("review_history") == "complete"
                        else None
                    )
                    result["exploration"] = exploration_trace(
                        connection, self.subject_id, history, deadline
                    )
            except (
                sqlite3.Error,
                IntegrityError,
                KeyError,
                ValueError,
                TypeError,
                OverflowError,
                RecursionError,
                TimeoutError,
            ):
                pass  # An incomplete trace says nothing about service health.
            try:
                if (
                    result["exploration"].get("truncated")
                    and time.monotonic() < deadline
                    and connection.in_transaction
                ):
                    from noyra.cognition.exploration_trace import research_trend

                    result["research_trend"] = research_trend(connection, self.subject_id, deadline)
            except (
                sqlite3.Error,
                IntegrityError,
                KeyError,
                ValueError,
                TypeError,
                OverflowError,
                RecursionError,
                TimeoutError,
            ):
                pass  # Older gaps must not erase the validated recent window.
            try:
                if time.monotonic() < deadline and connection.in_transaction:
                    from noyra.cognition.exploration_trace import inquiry_quality

                    result["inquiry_quality"] = inquiry_quality(
                        connection, self.subject_id, deadline
                    )
            except (
                sqlite3.Error,
                IntegrityError,
                KeyError,
                ValueError,
                TypeError,
                OverflowError,
                RecursionError,
                TimeoutError,
            ):
                pass  # Optional private counts are not service health or research progress.
        except (OSError, sqlite3.Error, IntegrityError):
            # Incomplete queries never masquerade as zero usage or healthy state.
            pass
        finally:
            if connection is not None:
                connection.close()
        result["collection_ms"] = round((time.monotonic() - started) * 1000, 3)
        return result
