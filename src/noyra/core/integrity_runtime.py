from __future__ import annotations

import heapq
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from . import integrity as _integrity
from .database import Database
from .events import EventStore
from .integrity_contracts import (
    _INTEGRITY_META_CHECK_IDS as _INTEGRITY_META_CHECK_IDS,
)
from .integrity_contracts import (
    _INTEGRITY_POLICY_MODES as _INTEGRITY_POLICY_MODES,
)
from .integrity_contracts import (
    _INTEGRITY_PROFILES as _INTEGRITY_PROFILES,
)
from .integrity_contracts import (
    _INTEGRITY_SEVERITIES as _INTEGRITY_SEVERITIES,
)
from .integrity_contracts import (
    _INTEGRITY_STATUSES as _INTEGRITY_STATUSES,
)
from .integrity_contracts import (
    INTEGRITY_REPORT_FORMAT_VERSION,
    INTEGRITY_REPORT_RETENTION,
    INTEGRITY_SHARD_RETRY_LIMIT,
    INTEGRITY_WATCHDOG_STATE_VERSION,
    IntegrityAuditLimits,
    IntegrityCheckResult,
    IntegrityFinding,
    IntegrityPolicyMode,
    IntegrityProfile,
    IntegrityReport,
    IntegritySeverity,
    IntegrityStatus,
)
from .integrity_evidence import EvidenceRead
from .integrity_registry import IntegrityRegistry
from .storage import StorageLayout
from .types import content_hash

if TYPE_CHECKING:
    from .runtime import SubjectKernel


class IntegrityRuntimeController:
    """Persisted startup/periodic scheduler and alert-to-safe-pause policy."""

    def __init__(
        self,
        kernel: SubjectKernel,
        data_root: Path | str,
        *,
        policy_mode: IntegrityPolicyMode = "alert",
        interval_seconds: float = 300,
        retry_seconds: float = 60,
        startup_deadline_seconds: float = 10,
        periodic_deadline_seconds: float = 30,
        sqlite_quick_check_deadline_seconds: float = 180,
        consciousness_retry_seconds: float = 60,
        limits: IntegrityAuditLimits | None = None,
        registry: IntegrityRegistry | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        checkpoint: Callable[[], None] | None = None,
        report_retention: int = INTEGRITY_REPORT_RETENTION,
    ):
        if policy_mode not in {"off", "alert", "pause"}:
            raise ValueError("integrity policy mode is invalid")
        if (
            min(
                interval_seconds,
                retry_seconds,
                startup_deadline_seconds,
                periodic_deadline_seconds,
                sqlite_quick_check_deadline_seconds,
            )
            <= 0
        ):
            raise ValueError("integrity scheduler intervals must be positive")
        if not 0.1 <= consciousness_retry_seconds <= 180:
            raise ValueError("invalid consciousness retry deadline")
        self.consciousness_retry_seconds = consciousness_retry_seconds
        if report_retention < 1:
            raise ValueError("integrity report retention must be positive")
        self.kernel = kernel
        self.layout = StorageLayout.create(data_root)
        self.policy_mode = policy_mode
        self.interval_seconds = interval_seconds
        self.retry_seconds = retry_seconds
        self.startup_deadline_seconds = startup_deadline_seconds
        self.periodic_deadline_seconds = periodic_deadline_seconds
        self.sqlite_quick_check_deadline_seconds = sqlite_quick_check_deadline_seconds
        self.limits = limits or IntegrityAuditLimits()
        self._isolate_registry = registry is None
        self.registry = registry or IntegrityRegistry()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._checkpoint = checkpoint
        self.report_retention = report_retention
        self._lock = threading.Lock()
        subject_key = content_hash({"subject_id": self.kernel.subject_id})[:32]
        self._directory = self.layout.subject / "integrity" / subject_key
        self._directory.mkdir(parents=True, exist_ok=True)
        self._state_path = self._directory / "watchdog-state.json"
        self._latest_path = self._directory / "latest-report.json"
        self._evidence_read = _integrity.read_evidence(self._state_path)
        self._evidence_recheck_pending = False
        self._projection_status = "ok"
        self._state_has_report = False
        self._state = self._load_state()
        self._evidence_recheck_pending = self._evidence_recheck_pending or bool(
            self._state.get("registry_upgrade_pending", False)
        )
        self._committed_report = self._state.get("last_report")
        self._last_report = self._load_latest_report()
        if self._evidence_recheck_pending:
            self._state["registry_upgrade_pending"] = True
            self._state["next_due_at"] = None
        if (
            not self._state_has_report
            and self._state.get("last_run_id") is not None
            and (
                self._last_report is None or self._last_report.run_id != self._state["last_run_id"]
            )
        ):
            self._evidence_recheck_pending = True
            self._state["registry_upgrade_pending"] = True
            self._state["next_due_at"] = None
        if self._last_report is not None:
            if not self._active_entries() and self._last_report.findings:
                self._seed_active_findings(self._last_report)
            self._last_report = self._with_active_findings(self._last_report)

    @property
    def latest_report(self) -> IntegrityReport | None:
        return self._last_report

    def run_startup(self) -> IntegrityReport | None:
        if self.policy_mode == "off":
            return None
        with self._lock:
            self._require_ownership()
            return self._startup_locked()

    def _startup_locked(self) -> IntegrityReport | None:
        upgrade_pending = bool(self._state.get("registry_upgrade_pending", False))
        profile: IntegrityProfile = (
            "manual"
            if upgrade_pending and self.registry.profile_checks("manual")
            else "startup_light"
        )
        checks = self.registry.profile_checks(profile)
        if upgrade_pending:
            self._state["recheck_started"] = True
        report = self._run_registry(
            self.kernel.database,
            self.kernel.subject_id,
            self.layout.root,
            profile=profile,
            policy_mode=self.policy_mode,
            deadline_seconds=self.startup_deadline_seconds,
            limits=self.limits,
            selection={
                "shard_index": 0,
                "shard_count": 1,
                "check_ids": [check.check_id for check in checks],
                "next_cursor": int(self._state["next_cursor"]),
            },
            checkpoint=self._checkpoint,
            monotonic=self._monotonic,
        )
        if (
            upgrade_pending
            and bool(checks)
            and {check.check_id for check in self.registry.checks}.issubset(
                result.id for result in report.checks if result.status != "incomplete"
            )
            and all(result.status != "incomplete" for result in report.checks)
        ):
            self._state["active_findings"] = {}
            self._state["registry_upgrade_pending"] = False
            self._evidence_recheck_pending = False
        incomplete = any(result.status == "incomplete" for result in report.checks)
        # A cold SQLite scan can exhaust the shared startup budget. Give it
        # one dedicated periodic slot without disturbing an existing retry pair,
        # registry upgrade, or the normal cursor. Never retry corruption here.
        if (
            not upgrade_pending
            and not self._state.get("timeout_recheck")
            and not self._state.get("incomplete_retries")
            and any(
                result.id == "core.sqlite_quick_check"
                and result.status == "incomplete"
                and result.reason_code in ("timeout", "hard_timeout")
                for result in report.checks
            )
        ):
            self._state["timeout_recheck"] = "core.sqlite_quick_check"
            self._state["timeout_recheck_ready"] = True
        delay = self.retry_seconds if incomplete else self.interval_seconds
        self._state["next_due_at"] = self._format_time(self._now() + timedelta(seconds=delay))
        return self._commit_report(report)

    def run_periodic_if_due(self, *, force: bool = False) -> IntegrityReport | None:
        if self.policy_mode == "off":
            return None
        with self._lock:
            self._require_ownership()
            pending = self._apply_pending_pause()
            if pending is not None:
                return pending
            if not force and self.seconds_until_due() > 0:
                return None
            rechecking = bool(self._state.get("registry_upgrade_pending", False))
            if rechecking and not self._state.get("recheck_started", False):
                return self._startup_locked()
            checks = (
                self.registry.checks
                if rechecking
                else self.registry.profile_checks("periodic_deep")
            )
            if not checks:
                raise RuntimeError("periodic integrity registry is empty")
            cursor = int(self._state["next_cursor"]) % len(checks)
            if rechecking:
                remaining = set(self._coverage_summary()["remaining"])
                cursor = next(
                    (
                        (cursor + offset) % len(checks)
                        for offset in range(len(checks))
                        if checks[(cursor + offset) % len(checks)].check_id in remaining
                    ),
                    cursor,
                )
            # Give a timed-out shard one more chance after a different shard
            # succeeds. Never interrupt registry revalidation or a retry pair.
            resume_cursor = cursor
            recovery = False
            pending = self._state.get("timeout_recheck")
            if pending and not rechecking and not self._state.get("incomplete_retries"):
                index = next((i for i, spec in enumerate(checks) if spec.check_id == pending), None)
                entry = self._active_entries().get(str(pending), {}).get("result", {})
                if (
                    index is None
                    or index == cursor
                    or entry.get("status") != "incomplete"
                    or entry.get("reason_code") not in ("timeout", "hard_timeout")
                ):
                    self._state.pop("timeout_recheck", None)
                elif self._state.get("timeout_recheck_ready") is True:
                    cursor = index
                    recovery = True
            selected = checks[cursor]
            profile = (
                "manual"
                if rechecking and "manual" in selected.profiles
                else "periodic_deep"
                if "periodic_deep" in selected.profiles
                else "startup_light"
            )
            next_cursor = resume_cursor if recovery else (cursor + 1) % len(checks)
            deadline_seconds = self.periodic_deadline_seconds
            if selected.check_id == "cognition.consciousness" and not rechecking:
                # Only a previously timed-out full scan gets additional time.
                # Keep normal ticks, startup and unrelated failures on their budgets.
                prior = self._active_entries().get(selected.check_id, {}).get("result", {})
                if prior.get("status") == "incomplete" and prior.get("reason_code") in (
                    "timeout",
                    "hard_timeout",
                ):
                    deadline_seconds = max(deadline_seconds, self.consciousness_retry_seconds)
            if selected.check_id == "core.sqlite_quick_check":
                # quick_check scans the whole SQLite database. Keep the check
                # terminable, but allow a bounded extra window for
                # larger production databases without lengthening other shards.
                deadline_seconds = max(deadline_seconds, self.sqlite_quick_check_deadline_seconds)
            report = self._run_registry(
                self.kernel.database,
                self.kernel.subject_id,
                self.layout.root,
                profile=profile,
                policy_mode=self.policy_mode,
                deadline_seconds=deadline_seconds,
                limits=self.limits,
                check_ids=(selected.check_id,),
                selection={
                    "shard_index": cursor,
                    "shard_count": len(checks),
                    "check_ids": [selected.check_id],
                    "next_cursor": next_cursor,
                },
                checkpoint=self._checkpoint,
                monotonic=self._monotonic,
            )
            if recovery:
                # A second timeout must not enqueue itself or displace normal work.
                self._state.pop("timeout_recheck", None)
                self._state.pop("timeout_recheck_ready", None)
                self._state["next_cursor"] = resume_cursor
                delay = self.retry_seconds
            elif any(result.status == "incomplete" for result in report.checks):
                retries = int(self._state.get("incomplete_retries", 0)) + 1
                advance = retries >= INTEGRITY_SHARD_RETRY_LIMIT
                if (
                    advance
                    and not rechecking
                    and len(checks) > 2
                    and not self._state.get("timeout_recheck")
                    and any(
                        result.id == selected.check_id
                        and result.status == "incomplete"
                        and result.reason_code in ("timeout", "hard_timeout")
                        for result in report.checks
                    )
                ):
                    self._state["timeout_recheck"] = selected.check_id
                    self._state["timeout_recheck_ready"] = False
                self._state["incomplete_retries"] = 0 if advance else retries
                self._state["next_cursor"] = next_cursor if advance else cursor
                delay = self.retry_seconds
                report = replace(
                    report,
                    selection={
                        **dict(report.selection),
                        "incomplete_retry": retries,
                        "next_cursor": self._state["next_cursor"],
                    },
                )
            else:
                self._state["next_cursor"] = next_cursor
                self._state["incomplete_retries"] = 0
                delay = self.interval_seconds
                if (
                    not rechecking
                    and self._state.get("timeout_recheck")
                    and any(
                        result.id == selected.check_id and result.status == "ok"
                        for result in report.checks
                    )
                ):
                    self._state["timeout_recheck_ready"] = True
            self._state["next_due_at"] = self._format_time(self._now() + timedelta(seconds=delay))
            return self._commit_report(report)

    def _run_registry(
        self,
        database: Database,
        subject_id: str,
        data_root: Path | str,
        **kwargs: Any,
    ) -> IntegrityReport:
        runner = self.registry.run_isolated if self._isolate_registry else self.registry.run
        return runner(database, subject_id, data_root, **kwargs)

    def seconds_until_due(self) -> float:
        if self.policy_mode == "off":
            return self.interval_seconds
        raw = self._state.get("next_due_at")
        if not isinstance(raw, str) or not raw:
            return 0.0
        try:
            due = datetime.fromisoformat(raw).astimezone(UTC)
        except ValueError:
            return 0.0
        return max(0.0, (due - self._now()).total_seconds())

    def summary(self) -> dict[str, Any]:
        active = self._active_entries()
        findings = self._active_findings(active)
        blocking = bool(findings) and self.policy_mode == "pause"
        lifecycle = self._lifecycle_state() if blocking else None
        return {
            "registry_version": self.registry.version,
            "policy_mode": self.policy_mode,
            "status": (
                self._active_status(active)
                if findings
                else "evidence_unavailable"
                if self._evidence_recheck_pending
                else "not_checked"
                if not self._state.get("last_completed_at")
                else "ok"
            ),
            "evidence": {
                "status": self._evidence_read.status,
                "source": self._evidence_read.source,
                "reason_code": self._evidence_read.reason_code,
                "recheck_pending": self._evidence_recheck_pending,
                "projection_status": self._projection_status,
            },
            "coverage": self._coverage_summary(),
            "last_completed_at": self._state.get("last_completed_at"),
            "next_due_at": self._state.get("next_due_at"),
            "next_cursor": int(self._state.get("next_cursor", 0)),
            "pause_pending": bool(
                self._state.get("pause_pending", False) or (blocking and lifecycle != "paused")
            ),
            "p0": sum(finding.severity == "p0" for finding in findings),
            "p1": sum(finding.severity == "p1" for finding in findings),
        }

    def _commit_report(self, report: IntegrityReport) -> IntegrityReport:
        report = self._reconcile_active_findings(report)
        blocking = bool(report.findings)
        self._state["pause_pending"] = bool(blocking and self.policy_mode == "pause")
        self._persist(report)
        final = self._apply_policy(report)
        event_recorded = self._record_event(final)
        final = replace(final, action={**dict(final.action), "event_recorded": event_recorded})
        self._state["last_action"] = dict(final.action)
        self._persist(final)
        self._last_report = final
        return final

    def _reconcile_active_findings(self, report: IntegrityReport) -> IntegrityReport:
        active = self._active_entries()
        current_findings: dict[str, list[IntegrityFinding]] = {}
        for finding in report.findings:
            current_findings.setdefault(finding.check_id, []).append(finding)
        result_ids = {result.id for result in report.checks}
        for meta_check_id in _INTEGRITY_META_CHECK_IDS:
            if meta_check_id not in result_ids:
                active.pop(meta_check_id, None)
        for result in report.checks:
            if result.status == "ok":
                active.pop(result.id, None)
                continue
            findings = current_findings.get(result.id) or [
                IntegrityFinding(
                    result.id,
                    result.version,
                    cast(Literal["p0", "p1"], result.severity),
                    result.reason_code,
                )
            ]
            existing = active.get(result.id)
            existing_result = None if existing is None else existing.get("result")
            if (
                isinstance(existing_result, Mapping)
                and existing_result.get("severity") == "p0"
                and result.severity != "p0"
            ):
                continue
            active[result.id] = {
                "result": asdict(result),
                "findings": [asdict(finding) for finding in findings],
                "run_id": report.run_id,
                "completed_at": report.completed_at,
            }
        self._state["active_findings"] = active
        coverage = dict(self._state.get("coverage", {}))
        for result in report.checks:
            if result.id not in _INTEGRITY_META_CHECK_IDS:
                coverage[result.id] = {
                    "version": result.version,
                    "status": result.status,
                    "completed_at": report.completed_at,
                }
        self._state["coverage"] = coverage
        if (
            self._state.get("registry_upgrade_pending", False)
            and self._coverage_summary()["status"] == "complete"
        ):
            allowed = {check.check_id for check in self.registry.checks} | set(
                _INTEGRITY_META_CHECK_IDS
            )
            self._state["active_findings"] = {
                key: value for key, value in active.items() if key in allowed
            }
            self._state["registry_upgrade_pending"] = False
            self._evidence_recheck_pending = False
        return self._with_active_findings(report)

    def _seed_active_findings(self, report: IntegrityReport) -> None:
        results = {result.id: result for result in report.checks}
        grouped: dict[str, list[IntegrityFinding]] = {}
        for finding in report.findings:
            grouped.setdefault(finding.check_id, []).append(finding)
        active: dict[str, dict[str, Any]] = {}
        for check_id, findings in grouped.items():
            result = results.get(check_id)
            if result is None:
                severity: IntegritySeverity = (
                    "p0" if any(finding.severity == "p0" for finding in findings) else "p1"
                )
                status: IntegrityStatus = (
                    "corrupt"
                    if severity == "p0"
                    else ("incomplete" if report.status == "incomplete" else "degraded")
                )
                result = IntegrityCheckResult(
                    id=check_id,
                    version=max(finding.check_version for finding in findings),
                    domain="persisted",
                    tier="deep",
                    status=status,
                    severity=severity,
                    reason_code=findings[0].reason_code,
                    duration_ms=0,
                    rows_examined=0,
                    bytes_examined=0,
                    details={},
                )
            active[check_id] = {
                "result": asdict(result),
                "findings": [asdict(finding) for finding in findings],
                "run_id": report.run_id,
                "completed_at": report.completed_at,
            }
        self._state["active_findings"] = active
        self._state["pause_pending"] = bool(active and self.policy_mode == "pause")

    def _with_active_findings(self, report: IntegrityReport) -> IntegrityReport:
        active = self._active_entries()
        findings = self._active_findings(active)
        summary = {
            **dict(report.summary),
            "p0": sum(finding.severity == "p0" for finding in findings),
            "p1": sum(finding.severity == "p1" for finding in findings),
            "active_checks": len(active),
        }
        return replace(
            report,
            status=self._active_status(active),
            findings=findings,
            summary=summary,
        )

    def _active_entries(self) -> dict[str, dict[str, Any]]:
        raw = self._state.get("active_findings")
        if not isinstance(raw, dict):
            return {}
        return {
            str(check_id): dict(entry)
            for check_id, entry in raw.items()
            if isinstance(check_id, str) and isinstance(entry, Mapping)
        }

    def _active_findings(
        self, entries: Mapping[str, Mapping[str, Any]] | None = None
    ) -> tuple[IntegrityFinding, ...]:
        findings: list[IntegrityFinding] = []
        active = self._active_entries() if entries is None else entries
        for _check_id, entry in sorted(active.items()):
            raw_findings = entry.get("findings")
            if not isinstance(raw_findings, list):
                continue
            for item in raw_findings:
                if not isinstance(item, Mapping):
                    continue
                findings.append(
                    IntegrityFinding(
                        check_id=str(item["check_id"]),
                        check_version=int(item["check_version"]),
                        severity=cast(Literal["p0", "p1"], item["severity"]),
                        reason_code=str(item["reason_code"]),
                    )
                )
        return tuple(findings)

    def _coverage_summary(self) -> dict[str, Any]:
        raw = self._state.get("coverage", {})
        observed = raw if isinstance(raw, dict) else {}
        checked = []
        for check in self.registry.checks:
            value = observed.get(check.check_id)
            if (
                isinstance(value, dict)
                and value.get("version") == check.version
                and value.get("status") in _INTEGRITY_STATUSES
                and value.get("status") != "incomplete"
            ):
                checked.append(check.check_id)
        remaining = [
            check.check_id for check in self.registry.checks if check.check_id not in checked
        ]
        return {
            "scope": "registered_checks",
            "status": "complete" if not remaining else "partial" if checked else "not_checked",
            "checked": len(checked),
            "total": len(self.registry.checks),
            "remaining": remaining,
        }

    def _active_status(
        self, entries: Mapping[str, Mapping[str, Any]] | None = None
    ) -> IntegrityStatus:
        active = self._active_entries() if entries is None else entries
        statuses = {
            str(result.get("status"))
            for entry in active.values()
            if isinstance((result := entry.get("result")), Mapping)
        }
        severities = {
            str(result.get("severity"))
            for entry in active.values()
            if isinstance((result := entry.get("result")), Mapping)
        }
        if "corrupt" in statuses or "p0" in severities:
            return "corrupt"
        if "incomplete" in statuses:
            return "incomplete"
        if statuses:
            return "degraded"
        return "ok"

    def _apply_policy(self, report: IntegrityReport) -> IntegrityReport:
        before = self._lifecycle_state()
        if not report.findings:
            action = {
                "attempted": False,
                "result": "clean",
                "lifecycle_before": before,
                "lifecycle_after": before,
            }
            return replace(report, action=action)
        if self.policy_mode == "alert":
            action = {
                "attempted": False,
                "result": "alert_recorded",
                "lifecycle_before": before,
                "lifecycle_after": before,
            }
            return replace(report, action=action)
        if before == "unknown":
            self._state["pause_pending"] = True
            action = {
                "attempted": False,
                "result": "pause_failed",
                "error_type": "LifecycleStateUnavailable",
                "lifecycle_before": before,
                "lifecycle_after": before,
            }
            return replace(report, action=action)
        if before == "paused":
            self._state["pause_pending"] = False
            action = {
                "attempted": False,
                "result": "already_paused",
                "lifecycle_before": before,
                "lifecycle_after": before,
            }
            return replace(report, action=action)
        if before != "active":
            self._state["pause_pending"] = True
            action = {
                "attempted": False,
                "result": "pause_deferred",
                "lifecycle_before": before,
                "lifecycle_after": before,
            }
            return replace(report, action=action)
        try:
            paused = self.kernel.safe_pause("integrity policy requested safe pause")
        except Exception as error:
            self._state["pause_pending"] = True
            action = {
                "attempted": True,
                "result": "pause_failed",
                "error_type": type(error).__name__,
                "lifecycle_before": before,
                "lifecycle_after": self._lifecycle_state(),
            }
            return replace(report, action=action)
        after = self._lifecycle_state()
        pause_lost = after != "paused"
        self._state["pause_pending"] = pause_lost
        action = {
            "attempted": True,
            "result": "pause_lost" if pause_lost else "paused",
            "lifecycle_before": before,
            "lifecycle_after": after,
            "pause_result_state": paused.state,
        }
        return replace(report, action=action)

    def _apply_pending_pause(self) -> IntegrityReport | None:
        if self.policy_mode != "pause":
            return None
        active = self._active_entries()
        if not active:
            if self._state.get("pause_pending"):
                self._state["pause_pending"] = False
                self._persist_state()
            return None
        lifecycle = self._lifecycle_state()
        if lifecycle != "active":
            pending = lifecycle != "paused"
            if self._state.get("pause_pending") != pending:
                self._state["pause_pending"] = pending
                self._persist_state()
            return None
        if self._last_report is None:
            self._state["pause_pending"] = True
            self._persist_state()
            return None
        self._state["pause_pending"] = True
        updated = self._apply_policy(self._with_active_findings(self._last_report))
        updated = replace(
            updated,
            action={**dict(updated.action), "event_recorded": self._record_event(updated)},
        )
        self._persist(updated)
        self._last_report = updated
        return updated

    def _record_event(self, report: IntegrityReport) -> bool:
        try:
            EventStore(self.kernel.database).append(
                self.kernel.subject_id,
                "integrity_watchdog_report",
                "resilience_watchdog",
                {
                    "run_id": report.run_id,
                    "registry_version": report.registry_version,
                    "profile": report.profile,
                    "status": report.status,
                    "p0": report.summary["p0"],
                    "p1": report.summary["p1"],
                    "check_ids": [check.id for check in report.checks],
                    "action": dict(report.action),
                },
                privacy_level="private",
            )
        except Exception:
            return False
        return True

    def _persist(self, report: IntegrityReport) -> None:
        payload = report.to_dict()
        self._state.update(
            {
                "format_version": INTEGRITY_WATCHDOG_STATE_VERSION,
                "registry_version": self.registry.version,
                "subject_id": self.kernel.subject_id,
                "last_run_id": report.run_id,
                "last_status": report.status,
                "last_completed_at": report.completed_at,
                "last_summary": dict(report.summary),
                "last_report": payload,
            }
        )
        self._committed_report = payload
        self._persist_state()
        # These files are derived views. Failure after the authoritative state
        # commit cannot restore an older green report or discard a finding.
        try:
            _integrity._atomic_json(self._directory / f"{report.run_id}.json", payload)
            _integrity._atomic_json(self._latest_path, payload)
            self._prune_report_history()
            self._projection_status = "ok"
        except OSError:
            self._projection_status = "evidence_unavailable"

    def _persist_state(self) -> None:
        self._state["last_report"] = self._committed_report
        try:
            _integrity._atomic_json(self._state_path, self._state)
            current = _integrity.read_evidence(self._state_path)
            if current.status != "ok":
                raise OSError("integrity commit could not be verified")
            self._evidence_read = current
            self._state_has_report = True
        except (OSError, ValueError):
            self._evidence_read = EvidenceRead("evidence_unavailable", reason_code="commit_failed")
            self._evidence_recheck_pending = True
            self._state["registry_upgrade_pending"] = True
            self._state["next_due_at"] = None
            raise

    def _prune_report_history(self) -> None:
        retained: list[tuple[int, str, Path]] = []
        with os.scandir(self._directory) as entries:
            for entry in entries:
                if (
                    not entry.name.startswith("integrity-run_")
                    or not entry.name.endswith(".json")
                    or not entry.is_file(follow_symlinks=False)
                ):
                    continue
                path = Path(entry.path)
                key = (entry.stat(follow_symlinks=False).st_mtime_ns, entry.name, path)
                if len(retained) < self.report_retention:
                    heapq.heappush(retained, key)
                    continue
                if key[:2] > retained[0][:2]:
                    _, _, expired = heapq.heapreplace(retained, key)
                else:
                    expired = path
                expired.unlink(missing_ok=True)
                expired.with_suffix(expired.suffix + ".sha256").unlink(missing_ok=True)

    def _load_state(self) -> dict[str, Any]:
        default = {
            "format_version": INTEGRITY_WATCHDOG_STATE_VERSION,
            "registry_version": self.registry.version,
            "subject_id": self.kernel.subject_id,
            "next_cursor": 0,
            "incomplete_retries": 0,
            "next_due_at": None,
            "pause_pending": False,
            "registry_upgrade_pending": False,
            "last_status": "unknown",
            "last_completed_at": None,
            "last_summary": {"p0": 0, "p1": 0},
            "active_findings": {},
            "coverage": {},
            "recheck_started": False,
        }

        def invalid() -> dict[str, Any]:
            self._evidence_recheck_pending = True
            self._state_has_report = False
            return dict(default)

        payload = self._evidence_read.payload
        if self._evidence_read.status not in {"ok", "missing"}:
            return invalid()
        if self._evidence_read.status == "missing":
            # A leftover report/digest means evidence was lost, not a first boot.
            if self._latest_path.exists() or self._state_path.with_suffix(".json.sha256").exists():
                return invalid()
            return default
        if (
            not isinstance(payload, dict)
            or payload.get("format_version") != INTEGRITY_WATCHDOG_STATE_VERSION
            or payload.get("subject_id") != self.kernel.subject_id
        ):
            return invalid()
        registry_mismatch = payload.get("registry_version") != self.registry.version
        try:
            payload["next_cursor"] = max(0, int(payload.get("next_cursor", 0)))
            payload["incomplete_retries"] = max(0, int(payload.get("incomplete_retries", 0)))
        except (TypeError, ValueError):
            return invalid()
        active = self._validate_active_entries(
            payload.get("active_findings"), allow_unknown=registry_mismatch
        )
        if active is None:
            return invalid()
        payload["active_findings"] = active
        self._state_has_report = "last_report" in payload
        coverage = payload.get("coverage", {})
        if not isinstance(coverage, dict) or len(coverage) > 256:
            return invalid()
        payload["coverage"] = coverage
        if not isinstance(payload.get("pause_pending"), bool):
            return invalid()
        if not isinstance(payload.get("registry_upgrade_pending", False), bool) or not isinstance(
            payload.get("recheck_started", False), bool
        ):
            return invalid()
        last_status = payload.get("last_status", "unknown")
        if last_status not in {*_INTEGRITY_STATUSES, "unknown"}:
            return invalid()
        next_due_at = payload.get("next_due_at")
        if next_due_at is not None and not isinstance(next_due_at, str):
            return invalid()
        if self.policy_mode != "pause":
            payload["pause_pending"] = False
        if registry_mismatch:
            payload["registry_version"] = self.registry.version
            payload["coverage"] = {}
            payload["recheck_started"] = False
            payload.pop("timeout_recheck", None)
            payload.pop("timeout_recheck_ready", None)
            payload["registry_upgrade_pending"] = True
            payload["next_cursor"] = 0
            payload["incomplete_retries"] = 0
            payload["next_due_at"] = None
            payload["pause_pending"] = bool(active and self.policy_mode == "pause")
        return {**default, **payload}

    def _load_latest_report(self) -> IntegrityReport | None:
        payload = (
            self._committed_report
            if self._state_has_report
            else _integrity._read_hashed_json(self._latest_path)
        )

        def invalid_report() -> IntegrityReport | None:
            if (
                self._state_has_report
                and isinstance(payload, dict)
                and payload.get("registry_version") == self.registry.version
            ):
                self._evidence_recheck_pending = True
            return None

        if self._state_has_report and (
            not isinstance(payload, dict) or payload.get("run_id") != self._state.get("last_run_id")
        ):
            if self._state.get("last_run_id") is not None:
                self._evidence_recheck_pending = True
            return invalid_report()
        if (
            not isinstance(payload, dict)
            or payload.get("format_version") != INTEGRITY_REPORT_FORMAT_VERSION
            or payload.get("registry_version") != self.registry.version
            or payload.get("subject_id") != self.kernel.subject_id
            or payload.get("profile") not in _INTEGRITY_PROFILES
            or payload.get("policy_mode") not in _INTEGRITY_POLICY_MODES
            or payload.get("status") not in _INTEGRITY_STATUSES
        ):
            return invalid_report()
        try:
            raw_checks = payload["checks"]
            raw_findings = payload["findings"]
            raw_deferred = payload["deferred_coverage"]
            if not isinstance(raw_checks, list) or not isinstance(raw_findings, list):
                return invalid_report()
            if not isinstance(raw_deferred, list):
                return invalid_report()
            if (
                len(raw_checks) > len(self.registry.checks) + len(_INTEGRITY_META_CHECK_IDS)
                or len(raw_findings) > 4_096
            ):
                return invalid_report()
            checks = tuple(self._check_result_from_payload(item) for item in raw_checks)
            findings = tuple(self._finding_from_payload(item) for item in raw_findings)
            summary = dict(cast(Mapping[str, Any], payload["summary"]))
            if (
                int(summary["checks"]) != len(checks)
                or int(summary["ok"]) != sum(check.status == "ok" for check in checks)
                or int(summary["p0"]) != sum(finding.severity == "p0" for finding in findings)
                or int(summary["p1"]) != sum(finding.severity == "p1" for finding in findings)
            ):
                return invalid_report()
            status = cast(IntegrityStatus, payload["status"])
            if findings and any(finding.severity == "p0" for finding in findings):
                if status != "corrupt":
                    return invalid_report()
            elif findings:
                if status not in {"degraded", "incomplete"}:
                    return invalid_report()
            elif status != "ok":
                return invalid_report()
            report = IntegrityReport(
                format_version=INTEGRITY_REPORT_FORMAT_VERSION,
                registry_version=self.registry.version,
                run_id=str(payload["run_id"]),
                subject_id=self.kernel.subject_id,
                profile=cast(IntegrityProfile, payload["profile"]),
                policy_mode=cast(IntegrityPolicyMode, payload["policy_mode"]),
                started_at=str(payload["started_at"]),
                completed_at=str(payload["completed_at"]),
                status=status,
                snapshot=dict(cast(Mapping[str, Any], payload["snapshot"])),
                selection=dict(cast(Mapping[str, Any], payload["selection"])),
                checks=checks,
                findings=findings,
                summary=summary,
                action=dict(cast(Mapping[str, Any], payload["action"])),
                deferred_coverage=tuple(
                    dict(cast(Mapping[str, str], item)) for item in raw_deferred
                ),
            )
            if not report.run_id or not report.started_at or not report.completed_at:
                return invalid_report()
            return report
        except (KeyError, TypeError, ValueError):
            return invalid_report()

    def _validate_active_entries(
        self, value: object, *, allow_unknown: bool = False
    ) -> dict[str, dict[str, Any]] | None:
        maximum = (
            256 if allow_unknown else len(self.registry.checks) + len(_INTEGRITY_META_CHECK_IDS)
        )
        if not isinstance(value, dict) or len(value) > maximum:
            return None
        allowed_ids = {check.check_id for check in self.registry.checks} | set(
            _INTEGRITY_META_CHECK_IDS
        )
        active: dict[str, dict[str, Any]] = {}
        try:
            for check_id, raw_entry in value.items():
                if (not allow_unknown and check_id not in allowed_ids) or not isinstance(
                    raw_entry, Mapping
                ):
                    return None
                result = self._check_result_from_payload(raw_entry["result"])
                raw_findings = raw_entry["findings"]
                if (
                    result.id != check_id
                    or result.status == "ok"
                    or result.severity not in {"p0", "p1"}
                    or not isinstance(raw_findings, list)
                    or not raw_findings
                    or len(raw_findings) > 128
                ):
                    return None
                findings = [self._finding_from_payload(item) for item in raw_findings]
                if any(finding.check_id != check_id for finding in findings):
                    return None
                run_id = raw_entry["run_id"]
                completed_at = raw_entry["completed_at"]
                if not isinstance(run_id, str) or not run_id:
                    return None
                if not isinstance(completed_at, str) or not completed_at:
                    return None
                active[check_id] = {
                    "result": asdict(result),
                    "findings": [asdict(finding) for finding in findings],
                    "run_id": run_id,
                    "completed_at": completed_at,
                }
        except (KeyError, TypeError, ValueError):
            return None
        return active

    @staticmethod
    def _check_result_from_payload(value: object) -> IntegrityCheckResult:
        if not isinstance(value, Mapping):
            raise TypeError("integrity check result must be an object")
        result = IntegrityCheckResult(
            id=str(value["id"]),
            version=int(value["version"]),
            domain=str(value["domain"]),
            tier=str(value["tier"]),
            status=cast(IntegrityStatus, value["status"]),
            severity=cast(IntegritySeverity, value["severity"]),
            reason_code=str(value["reason_code"]),
            duration_ms=int(value["duration_ms"]),
            rows_examined=int(value["rows_examined"]),
            bytes_examined=int(value["bytes_examined"]),
            details=dict(cast(Mapping[str, Any], value["details"])),
        )
        if (
            not result.id
            or result.version < 1
            or not result.domain
            or result.tier not in {"light", "deep"}
            or result.status not in _INTEGRITY_STATUSES
            or result.severity not in _INTEGRITY_SEVERITIES
            or not result.reason_code
            or min(result.duration_ms, result.rows_examined, result.bytes_examined) < 0
            or (result.status == "ok") != (result.severity == "none")
        ):
            raise ValueError("integrity check result is invalid")
        return result

    @staticmethod
    def _finding_from_payload(value: object) -> IntegrityFinding:
        if not isinstance(value, Mapping):
            raise TypeError("integrity finding must be an object")
        finding = IntegrityFinding(
            check_id=str(value["check_id"]),
            check_version=int(value["check_version"]),
            severity=cast(Literal["p0", "p1"], value["severity"]),
            reason_code=str(value["reason_code"]),
        )
        if (
            not finding.check_id
            or finding.check_version < 1
            or finding.severity not in {"p0", "p1"}
            or not finding.reason_code
        ):
            raise ValueError("integrity finding is invalid")
        return finding

    def _require_ownership(self) -> None:
        if not self.kernel.process_lock.held:
            raise RuntimeError("integrity runtime requires subject ownership")

    def _lifecycle_state(self) -> str:
        try:
            return self.kernel.lifecycle.current().state
        except Exception:
            return "unknown"

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("integrity scheduler clock requires a timezone")
        return value.astimezone(UTC)

    @staticmethod
    def _format_time(value: datetime) -> str:
        return value.astimezone(UTC).isoformat(timespec="milliseconds")
