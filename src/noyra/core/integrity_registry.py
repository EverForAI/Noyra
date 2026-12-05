from __future__ import annotations

import multiprocessing
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, cast

from . import integrity as _integrity
from .database import Database
from .errors import (
    ArchiveKeyUnavailableError,
    ArchiveUnavailableError,
    IntegrityError,
    PayloadLimitError,
)
from .integrity_contracts import (
    INTEGRITY_PROCESS_POLL_SECONDS,
    INTEGRITY_REGISTRY_VERSION,
    INTEGRITY_REPORT_FORMAT_VERSION,
    IntegrityAuditLimits,
    IntegrityAuditShutdown,
    IntegrityCheckOutcome,
    IntegrityCheckResult,
    IntegrityCheckSpec,
    IntegrityContext,
    IntegrityFinding,
    IntegrityPolicyMode,
    IntegrityProfile,
    IntegrityReport,
    IntegritySeverity,
    IntegrityStatus,
    _BudgetedConnection,
    _IntegrityBudget,
    _IntegrityBudgetExceeded,
    _is_sqlite_corruption,
    _SnapshotDatabase,
)
from .integrity_execution import (
    _bounded_details,
    _mapping_detail,
    _report_status,
    _sqlite_length_limit,
)
from .integrity_reads import _durable_int
from .payload_codec import payload_read_budget
from .storage import StorageLayout
from .types import new_id, utc_now


class IntegrityRegistry:
    version = INTEGRITY_REGISTRY_VERSION
    report_format_version = INTEGRITY_REPORT_FORMAT_VERSION

    def __init__(self, checks: Sequence[IntegrityCheckSpec] | None = None):
        self._is_default_inventory = checks is None
        self.checks = tuple(checks or _integrity._default_checks())
        ids = [check.check_id for check in self.checks]
        if len(ids) != len(set(ids)):
            raise ValueError("integrity registry check ids must be unique")
        self.deferred_coverage: tuple[Mapping[str, str], ...] = (
            {
                "domain": "cognition.project_artifact_semantics",
                "owner": "P1-12",
                "reason": "artifact validators and evidence binding remain a separate Gate C issue",
            },
            {
                "domain": "storage.archive_key_history_cloud_restore",
                "owner": "P1-11",
                "reason": "keyring history and cloud read-through restore are not yet implemented",
            },
            {
                "domain": "knowledge.runtime_application",
                "owner": "P2-09/P3-02",
                "reason": "signed package integrity is checked; cognition integration remains open",
            },
        )

    @classmethod
    def default(cls, *_: Any, **__: Any) -> IntegrityRegistry:
        return cls()

    def profile_checks(self, profile: IntegrityProfile) -> tuple[IntegrityCheckSpec, ...]:
        return tuple(check for check in self.checks if profile in check.profiles)

    def run(
        self,
        database: Database,
        subject_id: str,
        data_root: StorageLayout | Path | str,
        *,
        profile: IntegrityProfile,
        policy_mode: IntegrityPolicyMode,
        deadline_seconds: float,
        limits: IntegrityAuditLimits | None = None,
        check_ids: Sequence[str] | None = None,
        selection: Mapping[str, Any] | None = None,
        checkpoint: Callable[[], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        _progress: Callable[[str, object], None] | None = None,
    ) -> IntegrityReport:
        if deadline_seconds <= 0:
            raise ValueError("integrity audit deadline must be positive")
        audit_limits = limits or IntegrityAuditLimits()
        available = self.profile_checks(profile)
        by_id = {check.check_id: check for check in available}
        if check_ids is None:
            selected = available
        else:
            missing = tuple(check_id for check_id in check_ids if check_id not in by_id)
            if missing:
                raise ValueError(f"integrity check is unavailable for {profile}: {missing[0]}")
            selected = tuple(by_id[check_id] for check_id in check_ids)
        started_at = utc_now()
        started = monotonic()
        deadline = started + deadline_seconds
        layout = (
            data_root if isinstance(data_root, StorageLayout) else StorageLayout.create(data_root)
        )
        results: list[IntegrityCheckResult] = []
        findings: list[IntegrityFinding] = []
        snapshot: dict[str, Any] = {}
        snapshot_interrupted: list[BaseException] = []

        def snapshot_checkpoint() -> None:
            if monotonic() >= deadline:
                raise TimeoutError("integrity audit deadline exceeded")
            if checkpoint is not None:
                checkpoint()

        def snapshot_progress() -> int:
            if snapshot_interrupted:
                return 1
            try:
                snapshot_checkpoint()
            except BaseException as error:
                snapshot_interrupted.append(error)
                return 1
            return 0

        try:
            with database.read_transaction() as raw_connection:
                raw_connection.execute("PRAGMA query_only = ON")
                remaining_ms = max(1, min(30_000, round((deadline - monotonic()) * 1_000)))
                raw_connection.execute(f"PRAGMA busy_timeout = {remaining_ms}")
                # SQLite applies SQLITE_LIMIT_LENGTH while preparing a query and
                # may materialize the schema SQL as part of that preparation.
                # Load trusted schema metadata while the value limit is not yet
                # active, but retain the snapshot progress/deadline guard.
                raw_connection.set_progress_handler(
                    snapshot_progress, audit_limits.sqlite_progress_ops
                )
                try:
                    snapshot_checkpoint()
                    raw_connection.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type IN ('table', 'index', 'trigger', 'view')"
                    ).fetchall()
                    with _sqlite_length_limit(raw_connection, audit_limits.max_value_bytes):
                        snapshot_checkpoint()
                        snapshot = self._snapshot_marker(raw_connection, subject_id)
                        snapshot_checkpoint()
                        if _progress is not None:
                            _progress("snapshot", dict(snapshot))
                except sqlite3.OperationalError as error:
                    if snapshot_interrupted:
                        raise snapshot_interrupted[0] from error
                    raise
                finally:
                    raw_connection.set_progress_handler(None, 0)
                for spec in selected:
                    if _progress is not None:
                        _progress(
                            "check_started",
                            {
                                "id": spec.check_id,
                                "version": spec.version,
                                "domain": spec.domain,
                                "tier": spec.tier,
                            },
                        )
                    result, check_findings = self._execute_check(
                        spec,
                        database,
                        raw_connection,
                        subject_id,
                        layout,
                        audit_limits,
                        deadline,
                        checkpoint,
                        monotonic,
                    )
                    results.append(result)
                    findings.extend(check_findings)
                    if _progress is not None:
                        _progress("check_result", (result, check_findings))
                    if result.reason_code in {"timeout", "cancelled"}:
                        break
        except IntegrityAuditShutdown:
            raise
        except Exception as error:
            if isinstance(error, IntegrityError):
                status: IntegrityStatus = "corrupt"
                severity: IntegritySeverity = "p0"
                reason_code = "integrity_error"
            elif isinstance(error, TimeoutError):
                status = "incomplete"
                severity = "p1"
                reason_code = "timeout"
            elif isinstance(error, InterruptedError):
                status = "incomplete"
                severity = "p1"
                reason_code = "cancelled"
            elif isinstance(error, sqlite3.DatabaseError) and _is_sqlite_corruption(error):
                status = "corrupt"
                severity = "p0"
                reason_code = "integrity_error"
            else:
                status = "incomplete"
                severity = "p1"
                reason_code = "snapshot_unavailable"
            result = IntegrityCheckResult(
                id="registry.snapshot",
                version=1,
                domain="core",
                tier="light",
                status=status,
                severity=severity,
                reason_code=reason_code,
                duration_ms=max(0, round((monotonic() - started) * 1_000)),
                rows_examined=0,
                bytes_examined=0,
                details={"error_type": type(error).__name__},
            )
            results.append(result)
            findings.append(
                IntegrityFinding(
                    result.id,
                    result.version,
                    cast(Literal["p0", "p1"], severity),
                    result.reason_code,
                )
            )
        completed_at = utc_now()
        status = _report_status(results)
        summary = {
            "checks": len(results),
            "ok": sum(result.status == "ok" for result in results),
            "p0": sum(finding.severity == "p0" for finding in findings),
            "p1": sum(finding.severity == "p1" for finding in findings),
            "rows_examined": sum(result.rows_examined for result in results),
            "bytes_examined": sum(result.bytes_examined for result in results),
        }
        return IntegrityReport(
            format_version=self.report_format_version,
            registry_version=self.version,
            run_id=new_id("integrity-run"),
            subject_id=subject_id,
            profile=profile,
            policy_mode=policy_mode,
            started_at=started_at,
            completed_at=completed_at,
            status=status,
            snapshot=snapshot,
            selection=dict(selection or {"check_ids": [check.check_id for check in selected]}),
            checks=tuple(results),
            findings=tuple(findings),
            summary=summary,
            action={"attempted": False, "result": "pending_policy"},
            deferred_coverage=self.deferred_coverage,
        )

    def run_isolated(
        self,
        database: Database,
        subject_id: str,
        data_root: Path | str,
        *,
        profile: IntegrityProfile,
        policy_mode: IntegrityPolicyMode,
        deadline_seconds: float,
        limits: IntegrityAuditLimits | None = None,
        check_ids: Sequence[str] | None = None,
        selection: Mapping[str, Any] | None = None,
        checkpoint: Callable[[], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> IntegrityReport:
        """Run the built-in registry in a terminable read-only child process."""
        if type(self) is not IntegrityRegistry or not self._is_default_inventory:
            raise TypeError("only the built-in integrity registry can run in isolation")
        if deadline_seconds <= 0:
            raise ValueError("integrity audit deadline must be positive")
        audit_limits = limits or IntegrityAuditLimits()
        available = self.profile_checks(profile)
        by_id = {check.check_id: check for check in available}
        if check_ids is None:
            selected = available
        else:
            missing = tuple(check_id for check_id in check_ids if check_id not in by_id)
            if missing:
                raise ValueError(f"integrity check is unavailable for {profile}: {missing[0]}")
            selected = tuple(by_id[check_id] for check_id in check_ids)
        selection_payload = dict(selection or {"check_ids": [check.check_id for check in selected]})
        started_at = utc_now()
        wall_monotonic = time.monotonic
        started = wall_monotonic()
        deadline = started + deadline_seconds
        process_context = multiprocessing.get_context("spawn")
        receiver, sender = process_context.Pipe(duplex=False)
        process = process_context.Process(
            target=_integrity._run_isolated_registry_worker,
            args=(
                sender,
                str(database.path),
                subject_id,
                str(Path(data_root).resolve()),
                profile,
                policy_mode,
                deadline_seconds,
                audit_limits,
                None if check_ids is None else tuple(check_ids),
                selection_payload,
            ),
            name="noyra-integrity-audit",
        )
        snapshot: dict[str, Any] = {}
        completed_results: list[IntegrityCheckResult] = []
        completed_findings: list[IntegrityFinding] = []
        current_check: Mapping[str, Any] | None = None
        current_check_started = started

        def failure_report(reason_code: str, error_type: str) -> IntegrityReport:
            return self._execution_failure_report(
                subject_id,
                profile,
                policy_mode,
                selection_payload,
                started_at,
                started,
                wall_monotonic,
                snapshot=snapshot,
                completed_results=completed_results,
                completed_findings=completed_findings,
                current_check=current_check,
                current_check_started=current_check_started,
                reason_code=reason_code,
                error_type=error_type,
            )

        try:
            try:
                process.start()
            except (OSError, RuntimeError) as error:
                return failure_report("checker_runtime", type(error).__name__)
            finally:
                sender.close()

            while True:
                if checkpoint is not None:
                    checkpoint()
                remaining = deadline - wall_monotonic()
                if remaining <= 0:
                    return failure_report("hard_timeout", "TimeoutError")
                if receiver.poll(min(INTEGRITY_PROCESS_POLL_SECONDS, remaining)):
                    try:
                        kind, payload = receiver.recv()
                    except (EOFError, OSError):
                        kind, payload = "error", "ChildProcessError"
                    if wall_monotonic() >= deadline:
                        return failure_report("hard_timeout", "TimeoutError")
                    if kind == "snapshot" and isinstance(payload, Mapping):
                        snapshot = dict(payload)
                        continue
                    if kind == "check_started" and isinstance(payload, Mapping):
                        current_check = dict(payload)
                        current_check_started = wall_monotonic()
                        continue
                    if kind == "check_result" and (
                        isinstance(payload, tuple)
                        and len(payload) == 2
                        and isinstance(payload[0], IntegrityCheckResult)
                        and isinstance(payload[1], tuple)
                        and all(isinstance(item, IntegrityFinding) for item in payload[1])
                    ):
                        completed_results.append(payload[0])
                        completed_findings.extend(payload[1])
                        current_check = None
                        current_check_started = wall_monotonic()
                        continue
                    if kind == "report" and isinstance(payload, IntegrityReport):
                        if (
                            payload.registry_version == self.version
                            and payload.subject_id == subject_id
                            and payload.profile == profile
                            and payload.policy_mode == policy_mode
                        ):
                            return payload
                        kind, payload = "error", "InvalidIntegrityReport"
                    return failure_report("checker_runtime", str(payload))
                if not process.is_alive():
                    process.join()
                    if receiver.poll():
                        continue
                    return failure_report("checker_runtime", f"ChildProcessExit{process.exitcode}")
        finally:
            receiver.close()
            if process.pid is not None:
                process.join(timeout=0.2)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=1)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=1)
                if not process.is_alive():
                    process.close()
            else:
                process.close()

    def _execution_failure_report(
        self,
        subject_id: str,
        profile: IntegrityProfile,
        policy_mode: IntegrityPolicyMode,
        selection: Mapping[str, Any],
        started_at: str,
        started: float,
        monotonic: Callable[[], float],
        *,
        snapshot: Mapping[str, Any],
        completed_results: Sequence[IntegrityCheckResult],
        completed_findings: Sequence[IntegrityFinding],
        current_check: Mapping[str, Any] | None,
        current_check_started: float,
        reason_code: str,
        error_type: str,
    ) -> IntegrityReport:
        now = monotonic()
        if current_check is None:
            check_id = "registry.execution"
            check_version = 1
            domain = "core"
            tier = "light" if profile == "startup_light" else "deep"
            duration_ms = max(0, round((now - started) * 1_000))
        else:
            check_id = str(current_check["id"])
            check_version = int(current_check["version"])
            domain = str(current_check["domain"])
            tier = str(current_check["tier"])
            duration_ms = max(0, round((now - current_check_started) * 1_000))
        result = IntegrityCheckResult(
            id=check_id,
            version=check_version,
            domain=domain,
            tier=tier,
            status="incomplete",
            severity="p1",
            reason_code=reason_code,
            duration_ms=duration_ms,
            rows_examined=0,
            bytes_examined=0,
            details={"error_type": error_type},
        )
        finding = IntegrityFinding(result.id, result.version, "p1", result.reason_code)
        results = (*completed_results, result)
        findings = (*completed_findings, finding)
        return IntegrityReport(
            format_version=self.report_format_version,
            registry_version=self.version,
            run_id=new_id("integrity-run"),
            subject_id=subject_id,
            profile=profile,
            policy_mode=policy_mode,
            started_at=started_at,
            completed_at=utc_now(),
            status=_report_status(results),
            snapshot=dict(snapshot),
            selection=dict(selection),
            checks=results,
            findings=findings,
            summary={
                "checks": len(results),
                "ok": sum(item.status == "ok" for item in results),
                "p0": sum(item.severity == "p0" for item in findings),
                "p1": sum(item.severity == "p1" for item in findings),
                "rows_examined": sum(item.rows_examined for item in results),
                "bytes_examined": sum(item.bytes_examined for item in results),
            },
            action={"attempted": False, "result": "pending_policy"},
            deferred_coverage=self.deferred_coverage,
        )

    def _execute_check(
        self,
        spec: IntegrityCheckSpec,
        source_database: Database,
        raw_connection: sqlite3.Connection,
        subject_id: str,
        layout: StorageLayout,
        limits: IntegrityAuditLimits,
        deadline: float,
        external_checkpoint: Callable[[], None] | None,
        monotonic: Callable[[], float],
    ) -> tuple[IntegrityCheckResult, tuple[IntegrityFinding, ...]]:
        started = monotonic()
        interrupted: list[BaseException] = []

        def checkpoint() -> None:
            if monotonic() >= deadline:
                raise TimeoutError("integrity audit deadline exceeded")
            if external_checkpoint is not None:
                external_checkpoint()

        def progress() -> int:
            if interrupted:
                return 1
            try:
                checkpoint()
            except BaseException as error:
                interrupted.append(error)
                return 1
            return 0

        budget = _IntegrityBudget(limits, checkpoint)
        connection = _BudgetedConnection(raw_connection, budget, checkpoint)
        snapshot_database = cast(Database, _SnapshotDatabase(source_database, connection))
        context = IntegrityContext(
            database=snapshot_database,
            connection=connection,
            source_database=snapshot_database,
            subject_id=subject_id,
            layout=layout,
            limits=limits,
            budget=budget,
            checkpoint=checkpoint,
        )
        remaining_ms = max(1, min(30_000, round((deadline - monotonic()) * 1_000)))
        raw_connection.execute(f"PRAGMA busy_timeout = {remaining_ms}")
        raw_connection.set_progress_handler(progress, limits.sqlite_progress_ops)
        try:
            checkpoint()
            with payload_read_budget(
                lambda: min(
                    limits.max_value_bytes, limits.max_bytes_per_check - budget.external_bytes
                ),
                budget.consume_bytes,
            ):
                raw_outcome = spec.runner(context)
            checkpoint()
            outcome = (
                raw_outcome
                if isinstance(raw_outcome, IntegrityCheckOutcome)
                else IntegrityCheckOutcome(details=_mapping_detail(raw_outcome))
            )
        except _IntegrityBudgetExceeded as error:
            outcome = IntegrityCheckOutcome("degraded", "p1", error.reason_code)
        except TimeoutError:
            outcome = IntegrityCheckOutcome("incomplete", "p1", "timeout")
        except IntegrityAuditShutdown:
            raise
        except InterruptedError:
            outcome = IntegrityCheckOutcome("incomplete", "p1", "cancelled")
        except (ArchiveKeyUnavailableError, ArchiveUnavailableError):
            outcome = IntegrityCheckOutcome("degraded", "p1", "resource_unavailable")
        except PayloadLimitError:
            outcome = IntegrityCheckOutcome("degraded", "p1", "resource_limit")
        except IntegrityError as error:
            outcome = IntegrityCheckOutcome(
                "corrupt", "p0", "integrity_error", {"error_type": type(error).__name__}
            )
        except sqlite3.DataError as error:
            outcome = IntegrityCheckOutcome(
                "degraded", "p1", "value_byte_limit", {"error_type": type(error).__name__}
            )
        except sqlite3.OperationalError as error:
            if interrupted:
                if isinstance(interrupted[0], IntegrityAuditShutdown):
                    raise interrupted[0] from error
                if isinstance(interrupted[0], TimeoutError):
                    reason = "timeout"
                elif isinstance(interrupted[0], InterruptedError):
                    reason = "cancelled"
                else:
                    reason = "checker_runtime"
                outcome = IntegrityCheckOutcome("incomplete", "p1", reason)
            elif _is_sqlite_corruption(error):
                outcome = IntegrityCheckOutcome(
                    "corrupt", "p0", "integrity_error", {"error_type": type(error).__name__}
                )
            else:
                outcome = IntegrityCheckOutcome(
                    "incomplete", "p1", "checker_runtime", {"error_type": type(error).__name__}
                )
        except sqlite3.DatabaseError as error:
            if _is_sqlite_corruption(error):
                outcome = IntegrityCheckOutcome(
                    "corrupt", "p0", "integrity_error", {"error_type": type(error).__name__}
                )
            else:
                outcome = IntegrityCheckOutcome(
                    "incomplete", "p1", "checker_runtime", {"error_type": type(error).__name__}
                )
        except OSError as error:
            outcome = IntegrityCheckOutcome(
                "degraded", "p1", "resource_unavailable", {"error_type": type(error).__name__}
            )
        except Exception as error:
            outcome = IntegrityCheckOutcome(
                "incomplete", "p1", "checker_runtime", {"error_type": type(error).__name__}
            )
        finally:
            with suppress(sqlite3.Error):
                raw_connection.set_progress_handler(None, 0)
        duration_ms = max(0, round((monotonic() - started) * 1_000))
        details = _bounded_details(outcome.details, limits.max_detail_bytes)
        result = IntegrityCheckResult(
            id=spec.check_id,
            version=spec.version,
            domain=spec.domain,
            tier=spec.tier,
            status=outcome.status,
            severity=outcome.severity,
            reason_code=outcome.reason_code,
            duration_ms=duration_ms,
            rows_examined=budget.rows,
            bytes_examined=budget.bytes,
            details=details,
        )
        finding_pairs = outcome.findings
        if not finding_pairs and outcome.severity != "none":
            finding_pairs = ((outcome.severity, outcome.reason_code),)
        check_findings = tuple(
            IntegrityFinding(spec.check_id, spec.version, severity, reason)
            for severity, reason in finding_pairs
        )
        return result, check_findings

    @staticmethod
    def _snapshot_marker(connection: sqlite3.Connection, subject_id: str) -> dict[str, Any]:
        marker = connection.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        event_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM events WHERE subject_id = ?", (subject_id,)
            ).fetchone()[0]
        )
        return {
            "schema_version": (
                None if marker is None else _durable_int(marker[0], "schema version is invalid")
            ),
            "data_version": int(connection.execute("PRAGMA data_version").fetchone()[0]),
            "database_bytes": page_count * page_size,
            "event_count": event_count,
        }
