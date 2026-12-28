from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Self
from unittest.mock import Mock, patch

import httpx

from noyra.capability import CapabilityGrant, CapabilityStore
from noyra.cognition import (
    AutonomousProjectManager,
    AutonomousProjectPhaseRecord,
    AutonomousProjectRecord,
    AutonomousResearch,
    CognitionSettings,
    ProjectExecutionError,
    ProjectExecutionLedger,
    ProjectExecutionRecord,
    ProjectPhaseExecutor,
    WorldSourceConfig,
)
from noyra.cognition.execution import (
    ProjectExecutionValidationError,
    _delivery_receipt,
    _prediction_calibration_rows,
    _run_prototype_tests,
    delivery_rules,
)
from noyra.core import Database, EventStore, IdentityStore, SubjectKernel
from noyra.core.errors import IntegrityError
from noyra.core.runtime_observation import RuntimeObserver
from noyra.core.types import canonical_json, content_hash
from noyra.mind import GoalCandidate, GoalStore
from noyra.model import (
    BudgetLimits,
    FakeProvider,
    ModelGateway,
    ModelLedger,
    ModelUsage,
    ProviderResponse,
)
from noyra.model.errors import ProviderCallError
from noyra.research import BrowserSearchExecutor
from noyra.world import (
    ObservationStore,
    PredictionProposal,
    PredictionStore,
    SafeWebReader,
    SourceRegistry,
)
from noyra.world.types import FetchedDocument


class ProjectExecutionIntegrityTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self: Self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database_path = self.root / "noyra.sqlite3"
        self.subject_id = "Noyra-p1-12"
        self.kernel = SubjectKernel(
            self.database_path,
            self.subject_id,
            content_hash({"seed": "m42-p1-12"}),
        )
        self.kernel.boot()
        self.kernel.orient()
        self.kernel.activate()
        self.clock_value = "2026-08-17T01:00:00.000+00:00"
        self.event = EventStore(self.kernel.database).append(
            self.subject_id,
            "world_evidence",
            "world",
            {"observation": "bounded execution evidence"},
            occurred_at=self.clock_value,
        )
        candidate = GoalStore(self.kernel.database).create_candidate(
            self.subject_id,
            GoalCandidate(
                title="Validate one bounded project output",
                description="Require executable acceptance before phase completion.",
                origin="self",
                priority=0.8,
                commitment=0.8,
                motive_emotion="curiosity",
            ),
            causal_source_ids=(self.event.event_id,),
            reason="P1-12 fixture goal",
        )
        self.goal = GoalStore(self.kernel.database).activate(
            candidate.goal_id,
            rationale="The integrity fixture is bounded and inspectable.",
            causal_source_ids=(self.event.event_id,),
        )

    def tearDown(self: Self) -> None:
        self.kernel.close()
        if os.name == "nt":
            # Cleanup must enumerate deep generations without changing tested paths.
            root = str(self.root)
            if not root.startswith("\\\\?\\"):
                root = "\\\\?\\UNC\\" + root[2:] if root.startswith("\\\\") else "\\\\?\\" + root
            shutil.rmtree(root)
        self.temporary.cleanup()

    def gateway(self: Self, payloads: list[Mapping[str, object]]) -> ModelGateway:
        provider = FakeProvider(
            [
                ProviderResponse(content=json.dumps(payload), usage=ModelUsage(300, 150))
                for payload in payloads
            ]
        )
        return ModelGateway(
            provider,
            ModelLedger(self.kernel.database),
            model="p1-12-fixture",
            limits=BudgetLimits(40, 500_000, 200_000, 5_000_000),
            resource_pool="economy",
        )

    def settings(self: Self) -> CognitionSettings:
        return CognitionSettings(
            enabled=True,
            sources=(
                WorldSourceConfig(
                    name="P1-12 source",
                    url="https://example.com/p1-12",
                    source_type="web",
                ),
            ),
            project_formation_interval_seconds=3_600,
            project_review_interval_seconds=300,
            max_project_model_calls_per_day=12,
            max_project_context_chars=64_000,
        )

    def formation(self: Self, output_type: str, project_type: str) -> dict[str, object]:
        criteria = ["A non-placeholder durable result exists."]
        if output_type == "software_prototype":
            criteria.append("noyra-check/v1:contains:index.html:Measured prototype")
        elif output_type == "research_note":
            criteria.append("noyra-check/v1:distinct-content:1")
        return {
            "disposition": "form",
            "summary": "A bounded executable acceptance fixture is warranted.",
            "goal_id": self.goal.goal_id,
            "project_type": project_type,
            "title": f"Validated {output_type}",
            "purpose": "Exercise one durable output validator.",
            "deliverable": "A canonical artifact joined to durable evidence.",
            "acceptance_criteria": ["The output passes its executable validator."],
            "size_class": "small",
            "estimated_duration_hours": 24.0,
            "budget": {
                "max_cycles": 6,
                "max_model_calls": 6,
                "max_searches": 4,
                "max_external_actions": 2,
                "max_storage_bytes": 100_000,
            },
            "phases": [
                {
                    "phase_key": "produce",
                    "title": "Produce output",
                    "objective": "Produce one inspectable result with durable provenance.",
                    "output_type": output_type,
                    "acceptance_criteria": criteria,
                    "dependency_keys": [],
                },
                {
                    "phase_key": "review",
                    "title": "Review output",
                    "objective": "Review the validated result and uncertainty.",
                    "output_type": "research_note",
                    "acceptance_criteria": ["The review cites durable evidence."],
                    "dependency_keys": ["produce"],
                },
            ],
            "source_event_ids": [self.event.event_id],
            "source_value_ids": [],
            "source_mission_id": None,
        }

    async def active_project(
        self: Self, output_type: str, project_type: str
    ) -> tuple[AutonomousProjectRecord, AutonomousProjectPhaseRecord]:
        if project_type == "software_prototype":
            CapabilityStore(self.kernel.database).grant(
                self.subject_id,
                CapabilityGrant(
                    capability_type="filesystem_write",
                    scope={"root": str(self.root / "workspace" / self.subject_id)},
                    issuer="fixture-operator",
                    rate_limit_per_hour=10,
                    side_effect=True,
                ),
                actor="fixture-operator",
            )
        manager = AutonomousProjectManager(
            self.kernel.database,
            self.subject_id,
            self.gateway([self.formation(output_type, project_type)]),
            self.settings(),
            clock=lambda: self.clock_value,
        )
        self.assertEqual(await manager.run_due(), "autonomous_project_planned")
        project = manager.projects()[0]
        phase = manager.phases(project.project_id)[0]
        self.clock_value = "2026-08-17T02:00:00.000+00:00"
        manager.gateway = self.gateway(
            [
                {
                    "project_id": project.project_id,
                    "phase_id": phase.phase_id,
                    "disposition": "activate",
                    "summary": "The bounded phase is ready.",
                    "reason": "Its resources and evidence remain available.",
                    "evidence_event_ids": [self.event.event_id],
                    "revised_budget": None,
                    "help_title": None,
                    "help_description": None,
                    "help_public_summary": None,
                }
            ]
        )
        self.assertEqual(await manager.run_due(), "autonomous_project_activate")
        return manager.get(project.project_id), manager.phases(project.project_id)[0]

    def record_observation(self: Self) -> str:
        source = SourceRegistry(self.kernel.database).register(
            self.subject_id,
            "P1-12 execution source",
            "https://example.com/p1-12-execution",
            "web",
            trust_score=0.8,
            status="active",
            reason="P1-12 analyzed evidence",
        )
        content = "The bounded observation was independently recorded."
        observation, _ = ObservationStore(self.kernel.database).record(
            self.subject_id,
            source.source_id,
            FetchedDocument(
                url=source.url,
                title="P1-12 evidence",
                content=content,
                content_hash=content_hash(content),
                media_type="text/plain",
                injection_signals=(),
                etag=None,
                last_modified=None,
                fetched_at="2026-08-17T02:10:00.000+00:00",
            ),
        )
        ObservationStore(self.kernel.database).mark(
            observation.observation_id, "analyzed", subject_id=self.subject_id
        )
        return observation.observation_id

    async def prediction_execution(
        self: Self,
    ) -> tuple[ProjectExecutionLedger, ProjectExecutionRecord]:
        project, phase = await self.active_project("prediction_record", "prediction")
        observation_id = self.record_observation()
        predictions = PredictionStore(self.kernel.database, clock=lambda: self.clock_value)
        for index in range(3):
            calibration = predictions.create(
                self.subject_id,
                PredictionProposal(
                    statement=f"Calibration outcome {index}",
                    probability=0.6,
                    target_at=f"2026-09-0{index + 1}T00:00:00.000+00:00",
                    resolution_criteria="The calibration observation remains analyzed.",
                ),
                evidence_observation_ids=(observation_id,),
                idempotency_key=f"p1-12-calibration-{index}",
            )
            predictions.resolve(
                calibration.prediction_id,
                outcome=True,
                evidence_observation_ids=(observation_id,),
                rationale="fixture calibration outcome",
            )
        executor = ProjectPhaseExecutor(self.kernel.database, self.subject_id, Mock())
        execution = await executor.run_phase(project, phase)
        self.assertEqual(execution.status, "executing")
        prediction_id = str(execution.acceptance["evidence"]["prediction_id"])
        target_at = str(execution.acceptance["evidence"]["target_at"])
        executor.predictions._clock = lambda: (
            datetime.fromisoformat(target_at) + timedelta(seconds=1)
        ).isoformat(timespec="milliseconds")
        executor.predictions.resolve(
            prediction_id,
            outcome=True,
            evidence_observation_ids=(observation_id,),
            rationale="fixture measured target outcome",
        )
        execution = await executor.run_phase(project, phase)
        self.assertEqual(execution.status, "succeeded")
        return executor.ledger, execution

    def reanchor_execution(self: Self, ledger: ProjectExecutionLedger, execution_id: str) -> None:
        with self.kernel.database.transaction() as connection:
            connection.execute("DROP TRIGGER IF EXISTS prevent_project_execution_revision_update")
            row = connection.execute(
                "SELECT * FROM autonomous_project_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            record = ledger._from_row(row)
            result_hash = ledger._result_hash(
                record,
                status=record.status,
                research_id=record.research_id,
                action_id=record.action_id,
                model_call_id=record.model_call_id,
                artifact_path=record.artifact_path,
                artifact_hash=record.artifact_hash,
                acceptance=record.acceptance,
                error_code=record.error_code,
                updated_at=record.updated_at,
                completed_at=record.completed_at,
            )
            revision = connection.execute(
                "SELECT * FROM autonomous_project_execution_revisions WHERE execution_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (execution_id,),
            ).fetchone()
            revision_state = content_hash(
                {
                    "execution_id": execution_id,
                    "status": revision["status"],
                    "result_hash": result_hash,
                    "reason": revision["reason"],
                    "created_at": revision["created_at"],
                }
            )
            connection.execute(
                "UPDATE autonomous_project_executions SET result_hash = ? WHERE execution_id = ?",
                (result_hash, execution_id),
            )
            connection.execute(
                "UPDATE autonomous_project_execution_revisions SET result_hash = ?, state_hash = ? "
                "WHERE revision_id = ?",
                (result_hash, revision_state, revision["revision_id"]),
            )

    async def test_prediction_result_restarts_with_joined_digests(self: Self) -> None:
        ledger, execution = await self.prediction_execution()
        self.assertEqual(ledger.verified(execution.execution_id).status, "succeeded")
        artifact = Path(execution.artifact_path or "")
        self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), execution.artifact_hash)
        self.assertEqual(execution.acceptance["validator"]["status"], "passed")

        restarted = ProjectExecutionLedger(Database(self.database_path), self.subject_id)
        self.assertEqual(restarted.verify_integrity(), 1)
        self.assertEqual(
            restarted.verified(execution.execution_id).result_hash, execution.result_hash
        )

    async def test_same_tick_prediction_revisions_reopen_with_joined_digests(self: Self) -> None:
        from noyra.core.types import new_id

        sequence = iter(range(100, 0, -1))

        def reverse_id(prefix: str) -> str:
            return f"pexec-rev_{next(sequence):032x}" if prefix == "pexec-rev" else new_id(prefix)

        with (
            patch(
                "noyra.cognition.execution.utc_now", return_value="2026-11-08T00:00:00.000+00:00"
            ),
            patch("noyra.cognition.execution.new_id", side_effect=reverse_id),
        ):
            ledger, execution = await self.prediction_execution()
        self.assertEqual(ledger.verified(execution.execution_id).status, "succeeded")
        with self.kernel.database.read_transaction() as connection:
            before = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM autonomous_project_execution_revisions WHERE execution_id=? "
                    "ORDER BY rowid",
                    (execution.execution_id,),
                )
            ]
        self.assertEqual(len({row["created_at"] for row in before}), 1)
        self.assertEqual(before[0]["status"], "prepared")
        self.assertEqual(before[-1]["status"], "succeeded")
        restarted = ProjectExecutionLedger(Database(self.database_path), self.subject_id)
        self.assertEqual(restarted.verify_integrity(), 1)
        self.assertEqual(
            restarted.verified(execution.execution_id).result_hash, execution.result_hash
        )
        with restarted.database.read_transaction() as connection:
            self.assertEqual(
                [
                    dict(row)
                    for row in connection.execute(
                        "SELECT * FROM autonomous_project_execution_revisions WHERE execution_id=? "
                        "ORDER BY rowid",
                        (execution.execution_id,),
                    )
                ],
                before,
            )

    async def test_execution_prepare_rejects_forged_subject_and_phase_bindings(self: Self) -> None:
        project, phase = await self.active_project("self_experiment", "self_development")
        ledger = ProjectExecutionLedger(self.kernel.database, self.subject_id)
        with self.assertRaises(ProjectExecutionError):
            ledger.get_or_prepare(
                replace(project, subject_id="Noyra-p1-12-foreign"),
                phase,
                workflow="self_experiment",
            )
        with self.assertRaises(ProjectExecutionError):
            ledger.get_or_prepare(
                project,
                replace(phase, project_id="project-foreign"),
                workflow="self_experiment",
            )

    async def test_tamper_matrix_rejects_artifact_evidence_source_and_revision_damage(
        self: Self,
    ) -> None:
        ledger, execution = await self.prediction_execution()
        artifact = Path(execution.artifact_path or "")
        original_payload = artifact.read_bytes()
        artifact.write_bytes(b'{"forged":true}')
        with self.assertRaises(IntegrityError):
            ledger.verify_integrity()
        artifact.write_bytes(original_payload)

        prediction_id = execution.acceptance["evidence"]["prediction_id"]
        foreign = "Noyra-p1-12-foreign"
        IdentityStore(self.kernel.database).ensure(foreign, content_hash({"subject": foreign}))
        with self.kernel.database.transaction() as connection:
            connection.execute(
                "UPDATE predictions SET subject_id = ? WHERE prediction_id = ?",
                (foreign, prediction_id),
            )
        with self.assertRaises(IntegrityError):
            ledger.verify_integrity()

        with self.kernel.database.transaction() as connection:
            connection.execute(
                "UPDATE predictions SET subject_id = ? WHERE prediction_id = ?",
                (self.subject_id, prediction_id),
            )
            connection.execute("DROP TRIGGER prevent_project_execution_revision_delete")
            connection.execute(
                "DELETE FROM autonomous_project_execution_revisions WHERE execution_id = ? "
                "AND status = 'executing'",
                (execution.execution_id,),
            )
        with self.assertRaises(IntegrityError):
            ledger.verify_integrity()

    async def test_forged_evidence_fails_even_when_result_and_revision_hashes_are_reanchored(
        self: Self,
    ) -> None:
        ledger, execution = await self.prediction_execution()
        artifact = Path(execution.artifact_path or "")
        acceptance = dict(execution.acceptance)
        evidence = dict(acceptance["evidence"])
        evidence["probability"] = 0.99
        acceptance["evidence"] = evidence
        acceptance["evidence_hash"] = content_hash(evidence)
        payload = canonical_json(evidence).encode("utf-8")
        artifact.write_bytes(payload)
        artifact_hash = hashlib.sha256(payload).hexdigest()
        with self.kernel.database.transaction() as connection:
            connection.execute(
                "UPDATE autonomous_project_executions SET acceptance_json = ?, artifact_hash = ? "
                "WHERE execution_id = ?",
                (canonical_json(acceptance), artifact_hash, execution.execution_id),
            )
        self.reanchor_execution(ledger, execution.execution_id)
        with self.assertRaises(IntegrityError):
            ledger.verify_integrity()

    async def test_prediction_resolution_evidence_requires_owned_analyzed_observations(
        self: Self,
    ) -> None:
        ledger, execution = await self.prediction_execution()
        prediction_id = str(execution.acceptance["evidence"]["prediction_id"])
        prediction = PredictionStore(self.kernel.database).get(prediction_id)
        foreign = "Noyra-p1-12-resolution-foreign"
        IdentityStore(self.kernel.database).ensure(foreign, content_hash({"subject": foreign}))
        source = SourceRegistry(self.kernel.database).register(
            foreign,
            "Foreign resolution source",
            "https://example.com/p1-12-foreign-resolution",
            "web",
            trust_score=0.8,
            status="active",
            reason="foreign prediction evidence fixture",
        )
        content = "A foreign subject recorded an unrelated measured outcome."
        observation, _ = ObservationStore(self.kernel.database).record(
            foreign,
            source.source_id,
            FetchedDocument(
                url=source.url,
                title="Foreign resolution evidence",
                content=content,
                content_hash=content_hash(content),
                media_type="text/plain",
                injection_signals=(),
                etag=None,
                last_modified=None,
                fetched_at="2026-08-17T04:00:00.000+00:00",
            ),
        )
        ObservationStore(self.kernel.database).mark(
            observation.observation_id, "analyzed", subject_id=foreign
        )
        with self.kernel.database.transaction() as connection:
            review = connection.execute(
                "SELECT * FROM prediction_reviews WHERE prediction_id = ? "
                "AND resulting_status = 'resolved'",
                (prediction_id,),
            ).fetchone()
            connection.execute("DROP TRIGGER prevent_prediction_review_update")
            connection.execute(
                "UPDATE prediction_reviews SET evidence_observation_ids_json = ?, state_hash = ? "
                "WHERE review_id = ?",
                (
                    canonical_json([observation.observation_id]),
                    PredictionStore._review_hash(
                        bool(prediction.outcome),
                        (observation.observation_id,),
                        review["rationale"],
                        "resolved",
                        prediction.brier_score,
                    ),
                    review["review_id"],
                ),
            )
        forged = dict(execution.acceptance["evidence"])
        forged["resolution_evidence_observation_ids"] = [observation.observation_id]
        with self.kernel.database.connection() as connection:
            phase = connection.execute(
                "SELECT * FROM autonomous_project_phases WHERE phase_id = ?",
                (execution.phase_id,),
            ).fetchone()
            with self.assertRaises(ProjectExecutionValidationError):
                ledger._validate_prediction_connection(connection, execution, forged, phase)

    def test_prediction_calibration_lookup_chunks_bound_ids_and_keeps_values_separate(
        self: Self,
    ) -> None:
        class RecordingConnection:
            def __init__(self: Self) -> None:
                self.queries: list[tuple[str, tuple[Any, ...]]] = []

            def execute(
                self: Self, statement: str, parameters: tuple[Any, ...]
            ) -> list[dict[str, Any]]:
                self.queries.append((statement, parameters))
                return [
                    {
                        "prediction_id": prediction_id,
                        "outcome": 1,
                        "resolved_at": "2026-08-17T01:00:00.000+00:00",
                    }
                    for prediction_id in parameters[1:]
                ]

        prediction_ids = [f"prediction-{index}" for index in range(1_001)]
        prediction_ids[0] = "prediction'legacy"
        connection = RecordingConnection()

        rows = _prediction_calibration_rows(connection, self.subject_id, prediction_ids)

        self.assertEqual(len(rows), len(prediction_ids))
        self.assertEqual(
            [len(parameters) - 1 for _, parameters in connection.queries], [400, 400, 201]
        )
        self.assertTrue(
            all(
                statement.count("?") == len(parameters)
                for statement, parameters in connection.queries
            )
        )
        self.assertTrue(
            all(prediction_ids[0] not in statement for statement, _ in connection.queries)
        )

    async def test_calibration_validation_checks_ownership_and_resolved_instant(self: Self) -> None:
        ledger, execution = await self.prediction_execution()
        evidence = dict(execution.acceptance["evidence"])
        other = "project-calibration-other"
        IdentityStore(self.kernel.database).ensure(other, content_hash(other))
        with self.kernel.database.connection() as connection:
            phase = connection.execute(
                "SELECT * FROM autonomous_project_phases WHERE phase_id=?", (execution.phase_id,)
            ).fetchone()
            ids = evidence["calibration_prediction_ids"]
            original = _prediction_calibration_rows(connection, self.subject_id, ids)
            self.assertEqual(set(original), set(ids))
            self.assertEqual(_prediction_calibration_rows(connection, other, ids), {})
            created_at = datetime.fromisoformat(
                connection.execute(
                    "SELECT created_at FROM predictions WHERE prediction_id=?",
                    (evidence["prediction_id"],),
                ).fetchone()[0]
            )
            from datetime import timezone

            # A later instant can have an earlier ISO timestamp as text.
            later = (created_at + timedelta(seconds=1)).astimezone(timezone(timedelta(hours=-7)))
            changed = {key: dict(row) for key, row in original.items()}
            changed[ids[0]]["resolved_at"] = later.isoformat()
            with (
                patch(
                    "noyra.cognition.execution._prediction_calibration_rows", return_value=changed
                ),
                self.assertRaisesRegex(
                    ProjectExecutionValidationError, "calibration sources are invalid"
                ),
            ):
                ledger._validate_prediction_connection(connection, execution, evidence, phase)

    async def test_prediction_validator_rejects_unhashable_calibration_ids(self: Self) -> None:
        ledger, execution = await self.prediction_execution()
        malformed = dict(execution.acceptance["evidence"])
        malformed["calibration_prediction_ids"] = [[], [], []]
        with self.kernel.database.connection() as connection:
            phase = connection.execute(
                "SELECT * FROM autonomous_project_phases WHERE phase_id = ?",
                (execution.phase_id,),
            ).fetchone()
            with self.assertRaises(ProjectExecutionValidationError):
                ledger._validate_prediction_connection(connection, execution, malformed, phase)

    async def test_missing_and_workspace_escaped_artifacts_are_rejected(self: Self) -> None:
        ledger, execution = await self.prediction_execution()
        artifact = Path(execution.artifact_path or "")
        payload = artifact.read_bytes()
        artifact.unlink()
        with self.assertRaises(IntegrityError):
            ledger.verify_integrity()

        artifact.write_bytes(payload)
        outside = self.root / "outside-evidence.json"
        outside.write_bytes(payload)
        with self.kernel.database.transaction() as connection:
            connection.execute(
                "UPDATE autonomous_project_executions SET artifact_path = ? WHERE execution_id = ?",
                (str(outside), execution.execution_id),
            )
        self.reanchor_execution(ledger, execution.execution_id)
        with self.assertRaises(IntegrityError):
            ledger.verify_integrity()

    async def test_placeholder_software_and_baseline_only_experiment_cannot_succeed(
        self: Self,
    ) -> None:
        project, phase = await self.active_project("software_prototype", "software_prototype")
        gateway = self.gateway(
            [
                {
                    "summary": "TODO placeholder",
                    "files": [{"path": "index.html", "content": "<h1>TODO</h1>"}],
                    "validation": ["The model claims this is complete."],
                }
            ]
        )
        software = await ProjectPhaseExecutor(
            self.kernel.database, self.subject_id, Mock(gateway=gateway)
        ).run_phase(project, phase)
        self.assertEqual(software.status, "blocked")
        self.assertEqual(software.error_code, "output_validation_failed")

    async def test_passing_self_tests_cannot_override_precommitted_check(self: Self) -> None:
        project, phase = await self.active_project("software_prototype", "software_prototype")
        manifest = {
            "version": 1,
            "tests": [{"name": "title", "path": "index.html", "contains": "Other title"}],
        }
        proposal = {
            "summary": "Measured prototype delivered.",
            "files": [
                {"path": "index.html", "content": "<h1>Other title</h1>"},
                {"path": "prototype-tests.json", "content": json.dumps(manifest)},
            ],
            "validation": ["Measured prototype is present."],
        }
        executor = ProjectPhaseExecutor(
            self.kernel.database, self.subject_id, Mock(gateway=self.gateway([proposal]))
        )
        result = await executor.run_phase(project, phase)
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.error_code, "delivery_criterion_failed_1")
        self.assertIsNone(result.artifact_path)
        self.assertNotIn("validator", result.acceptance)
        self.assertEqual(executor.ledger.verify_integrity(), 1)

    async def test_software_requires_and_records_bounded_declarative_tests(self: Self) -> None:
        project, phase = await self.active_project("software_prototype", "software_prototype")
        gateway = self.gateway(
            [
                {
                    "summary": "A complete bounded prototype with executable assertions.",
                    "files": [
                        {"path": "index.html", "content": "<h1>Measured prototype</h1>"},
                        {
                            "path": "prototype-tests.json",
                            "content": json.dumps(
                                {
                                    "version": 1,
                                    "tests": [
                                        {
                                            "name": "title-present",
                                            "path": "index.html",
                                            "contains": "Measured prototype",
                                        }
                                    ],
                                },
                                separators=(",", ":"),
                            ),
                        },
                    ],
                    "validation": ["The declarative test manifest passed."],
                }
            ]
        )
        software = await ProjectPhaseExecutor(
            self.kernel.database, self.subject_id, Mock(gateway=gateway)
        ).run_phase(project, phase)
        self.assertEqual(software.status, "succeeded")
        validator = software.acceptance["validator"]
        self.assertEqual(validator["delivery"]["passed_indices"], [1])
        self.assertEqual(validator["delivery"]["unmeasured_indices"], [0])
        self.assertEqual(validator["delivery"]["measurements"]["manifest_tests"], 1)
        self.assertIn("prototype_build", validator["checks"])
        self.assertIn("prototype_tests", validator["checks"])
        # A genuine execution is not yet a reviewed delivery. Exercise both
        # sides of the phase transition through the production observer.
        observer = RuntimeObserver(self.database_path, self.root, self.subject_id)
        before = observer.snapshot(cognition_enabled=True, interval_seconds=30)["goal_shadow"]
        self.assertEqual(before["goals"][0]["accepted_phases"], 0)
        manager = AutonomousProjectManager(
            self.kernel.database,
            self.subject_id,
            self.gateway(
                [
                    {
                        "project_id": project.project_id,
                        "phase_id": phase.phase_id,
                        "disposition": "complete_phase",
                        "summary": "The prototype passed its tests.",
                        "reason": "Execution and receipt are available for review.",
                        "evidence_event_ids": [self.event.event_id],
                        "revised_budget": None,
                        "help_title": None,
                        "help_description": None,
                        "help_public_summary": None,
                    }
                ]
            ),
            self.settings(),
            clock=lambda: "2026-08-17T03:00:00.000+00:00",
        )
        self.assertEqual(await manager.run_due(), "autonomous_project_complete_phase")
        original = GoalStore(self.kernel.database).get(self.goal.goal_id)
        observer.invalidate()
        after = observer.snapshot(cognition_enabled=True, interval_seconds=30)["goal_shadow"]
        goal = after["goals"][0]
        milestone = goal["contract"]["milestones"][0]
        self.assertEqual((milestone["kind"], milestone["state"]), ("delivery", "supported"))
        self.assertEqual(milestone["receipt"], str(software.result_hash)[:12])
        self.assertEqual(goal["goal_acceptance"], "not_assessed")
        self.assertEqual(goal["independent"]["status"], "needs_evidence")
        self.assertEqual(goal["legacy_increases"], 0)
        self.assertEqual(GoalStore(self.kernel.database).get(self.goal.goal_id), original)

    def test_vacuous_model_authored_negative_prototype_assertion_is_rejected(self: Self) -> None:
        with self.assertRaises(ProjectExecutionValidationError):
            _run_prototype_tests(
                {
                    "index.html": b"<h1>Measured output</h1>",
                    "prototype-tests.json": canonical_json(
                        {
                            "version": 1,
                            "tests": [
                                {
                                    "name": "vacuous",
                                    "path": "index.html",
                                    "not_contains": "a string that is absent",
                                }
                            ],
                        }
                    ).encode("utf-8"),
                }
            )

    async def test_collaboration_is_artifact_bound_while_self_experiment_awaits_follow_up(
        self: Self,
    ) -> None:
        project, phase = await self.active_project("collaboration_request", "collaboration")
        collaboration = await ProjectPhaseExecutor(
            self.kernel.database, self.subject_id, Mock()
        ).run_phase(project, phase)
        self.assertEqual(collaboration.status, "succeeded")
        self.assertTrue(Path(collaboration.artifact_path or "").is_file())

    async def test_baseline_only_self_experiment_awaits_independent_follow_up(self: Self) -> None:
        project, phase = await self.active_project("self_experiment", "self_development")
        experiment = await ProjectPhaseExecutor(
            self.kernel.database, self.subject_id, Mock()
        ).run_phase(project, phase)
        self.assertEqual(experiment.status, "executing")
        self.assertEqual(experiment.error_code, "self_experiment_follow_up_pending")

    async def test_self_experiment_succeeds_only_after_measured_follow_up(self: Self) -> None:
        project, phase = await self.active_project("self_experiment", "self_development")
        executor = ProjectPhaseExecutor(self.kernel.database, self.subject_id, Mock())
        baseline = await executor.run_phase(project, phase)
        self.assertEqual(baseline.status, "executing")
        follow_up = await executor.run_phase(project, phase)
        self.assertEqual(follow_up.status, "succeeded")
        evidence = follow_up.acceptance["evidence"]
        self.assertIn("follow_up_event_id", evidence)
        self.assertEqual(
            evidence["delta"],
            {
                key: evidence["follow_up"][key] - evidence["baseline"][key]
                for key in evidence["baseline"]
            },
        )
        self.assertEqual(executor.ledger.verify_integrity(), 1)

    async def test_self_experiment_events_are_bound_to_the_execution_phase(self: Self) -> None:
        project, phase = await self.active_project("self_experiment", "self_development")
        executor = ProjectPhaseExecutor(self.kernel.database, self.subject_id, Mock())
        await executor.run_phase(project, phase)
        execution = await executor.run_phase(project, phase)
        baseline_id = str(execution.acceptance["evidence"]["baseline_event_id"])
        with self.kernel.database.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM events WHERE event_id = ?", (baseline_id,)
            ).fetchone()
            payload = json.loads(row["payload_json"])
            payload["project_id"] = "project-foreign"
            connection.execute("DROP TRIGGER prevent_event_immutable_update")
            connection.execute(
                "UPDATE events SET payload_json = ?, payload_hash = ? WHERE event_id = ?",
                (canonical_json(payload), content_hash(payload), baseline_id),
            )
        with self.kernel.database.connection() as connection:
            phase_row = connection.execute(
                "SELECT * FROM autonomous_project_phases WHERE phase_id = ?",
                (execution.phase_id,),
            ).fetchone()
            with self.assertRaises(ProjectExecutionValidationError):
                executor.ledger._validate_self_experiment_connection(
                    connection,
                    execution,
                    execution.acceptance["evidence"],
                    phase_row,
                )

    async def test_prediction_without_calibration_stays_open(self: Self) -> None:
        project, phase = await self.active_project("prediction_record", "prediction")
        self.record_observation()
        executor = ProjectPhaseExecutor(self.kernel.database, self.subject_id, Mock())
        execution = await executor.run_phase(project, phase)
        self.assertEqual(execution.status, "executing")
        self.assertEqual(execution.error_code, "prediction_calibration_unavailable")
        self.assertEqual(execution.acceptance["evidence"]["status"], "pending_calibration")

    async def test_research_phase_unknown_never_becomes_failure_or_resends(self: Self) -> None:
        project, phase = await self.active_project("research_note", "research")
        gateway = self.gateway([])
        provider = FakeProvider(
            [ProviderCallError("provider_outcome_unknown", retryable=False, outcome_unknown=True)]
        )
        gateway.provider = provider
        research = AutonomousResearch(
            self.kernel.database,
            self.subject_id,
            gateway,
            self.settings(),
            secret_dir=self.root / "search",
        )
        try:
            executor = ProjectPhaseExecutor(self.kernel.database, self.subject_id, research)
            result = await executor.run_research_phase(project, phase)
            self.assertEqual(result.status, "unknown")
            self.assertIsNone(result.research_id)
            self.assertEqual(await executor.run_research_phase(project, phase), result)
            self.assertEqual(len(provider.requests), 1)
            self.assertEqual(executor.ledger.verify_integrity(), 1)
        finally:
            await research.aclose()

    async def test_research_phase_wait_reuses_attempt_without_previous_result(self: Self) -> None:
        project, phase = await self.active_project("research_note", "research")
        gateway = self.gateway([])
        research = AutonomousResearch(
            self.kernel.database,
            self.subject_id,
            gateway,
            self.settings(),
            secret_dir=self.root / "search",
        )
        try:
            executor = ProjectPhaseExecutor(self.kernel.database, self.subject_id, research)
            with patch.object(research, "_calls_today", return_value=100000):
                result = await executor.run_research_phase(project, phase)
                self.assertEqual(result.status, "executing")
                self.assertIsNone(result.research_id)
                self.assertEqual(await executor.run_research_phase(project, phase), result)
            self.assertEqual(executor.ledger.verify_integrity(), 1)
        finally:
            await research.aclose()

    async def test_research_phase_requires_actual_trial_evidence_and_obeys_action_budget(
        self: Self,
    ) -> None:
        project, phase = await self.active_project("research_note", "research")
        CapabilityStore(self.kernel.database).grant(
            self.subject_id,
            CapabilityGrant(
                capability_type="web_read",
                scope={"public_https": True},
                issuer="fixture",
                rate_limit_per_hour=20,
                side_effect=False,
            ),
            actor="operator",
        )
        plan: dict[str, object] = {
            "summary": "Search for independent evidence",
            "disposition": "search",
            "goal_id": self.goal.goal_id,
            "query": "independent evidence",
            "method": "browser",
            "provider_config_id": None,
            "expected_information": "Actual public page evidence",
            "reason": "Autonomous project evidence gap",
            "evidence_event_ids": [self.event.event_id],
        }
        page_requests: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.host == "www.bing.com":
                return httpx.Response(
                    200,
                    content=(
                        b"<rss><channel>"
                        b"<item><title>A</title><link>https://first.example/page</link></item>"
                        b"<item><title>B</title><link>https://second.example/page</link></item>"
                        b"</channel></rss>"
                    ),
                )
            page_requests.append(str(request.url))
            return httpx.Response(
                200,
                headers={"content-type": "text/plain"},
                text="Actual project evidence from a public source.",
            )

        async def resolver(host: str, port: int) -> list[str]:
            return ["8.8.8.8"]

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            reader = SafeWebReader(client=client, resolver=resolver, verify_peer_address=False)
            research = AutonomousResearch(
                self.kernel.database,
                self.subject_id,
                self.gateway([plan, {"sources": [], "follow_links": []}]),
                self.settings().model_copy(update={"max_search_rounds_per_run": 1}),
                secret_dir=self.root / "search",
                reader=reader,
                browser_search_executor=BrowserSearchExecutor(self.kernel.database, client=client),
            )
            try:
                executor = ProjectPhaseExecutor(self.kernel.database, self.subject_id, research)
                result = await executor.run_research_phase(project, phase)
                self.assertEqual(result.status, "succeeded")
                self.assertEqual(result.acceptance["contract_version"], "project-execution/v4")
                delivery = result.acceptance["validator"]["delivery"]
                self.assertEqual(delivery["measurements"]["distinct_contents"], 1)
                self.assertEqual(delivery["passed_indices"], [1])
                self.assertEqual(delivery["unmeasured_indices"], [0])
                manager = AutonomousProjectManager(
                    self.kernel.database, self.subject_id, self.gateway([]), self.settings()
                )
                review = manager._review_context(project).serialized
                self.assertIn("noyra-delivery/v1", review)
                self.assertNotIn("Actual project evidence", review)
                archive = result.acceptance["evidence"]["reading_archive"]
                self.assertEqual(archive["format"], "noyra-research-evidence/v1")
                self.assertEqual(archive["kind"], "verified_reading_archive")
                self.assertEqual(archive["verified_reading_count"], 1)
                self.assertEqual(len(archive["entries"]), 1)
                self.assertEqual(archive["entries"][0]["url"], "https://first.example/page")
                self.assertIn("Actual project evidence", archive["entries"][0]["excerpt"])
                self.assertTrue(archive["entries"][0]["accepted_for_research"])
                self.assertIn("not a synthesized", archive["interpretation"])
                with Path(result.artifact_path or "").open("rb") as artifact_file:
                    self.assertEqual(
                        json.loads(artifact_file.read()), result.acceptance["evidence"]
                    )
                self.assertEqual(executor.ledger.verify_integrity(), 1)
                self.assertEqual(research.verify_integrity(), 1)
                # One search plus one trial fills the project's two-action
                # envelope. The second candidate cannot send another request.
                self.assertEqual(page_requests, ["https://first.example/page"])
                with self.kernel.database.connection() as connection:
                    row = connection.execute(
                        "SELECT rounds_json FROM research_search_runs WHERE research_id=?",
                        (result.research_id,),
                    ).fetchone()
                attempts = json.loads(row[0])[-1]["read_attempts"]
                self.assertEqual(
                    [item["status"] for item in attempts], ["read", "project_action_budget"]
                )
                # Revalidate legacy payloads on the same durable run without rewriting history.
                with self.kernel.database.read_transaction() as connection:
                    for version in ("project-execution/v2", "project-execution/v3"):
                        legacy = dict(result.acceptance["evidence"])
                        if version == "project-execution/v2":
                            legacy.pop("reading_archive")
                        payload = canonical_json(legacy).encode()
                        validator = executor.ledger._validate_success_connection(
                            connection,
                            result,
                            {
                                "contract_version": version,
                                "evidence": legacy,
                                "evidence_hash": content_hash(legacy),
                            },
                            research_id=result.research_id,
                            action_id=None,
                            model_call_id=result.model_call_id,
                            artifact_path=result.artifact_path,
                            artifact_hash=hashlib.sha256(payload).hexdigest(),
                            validated_at=result.updated_at,
                            artifact_payload=payload,
                        )
                        self.assertNotIn("delivery", validator)
                # Uncommitted observation changes must be visible to the same verifier.
                with (
                    self.assertRaisesRegex(IntegrityError, "observation content hash mismatch"),
                    self.kernel.database.transaction() as connection,
                ):
                    connection.execute(
                        "UPDATE observations SET content=? WHERE observation_id=?",
                        ("changed", archive["entries"][0]["observation_id"]),
                    )
                    execution_row = connection.execute(
                        "SELECT * FROM autonomous_project_executions WHERE execution_id=?",
                        (result.execution_id,),
                    ).fetchone()
                    executor.ledger._verify_execution_connection(connection, execution_row)
                self.assertEqual(executor.ledger.verified(result.execution_id), result)
                Path(result.artifact_path or "").write_bytes(b"{}")
                with self.assertRaises(IntegrityError):
                    executor.ledger.verify_integrity()
            finally:
                await research.aclose()


class DeliveryRulesTest(unittest.TestCase):
    def test_unavailable_unsafe_and_malformed_checks_are_not_prose(self: Self) -> None:
        for rule in (
            "contains:../index.html:correct",
            "contains:prototype-tests.json:correct",
            "contains:index.html:ab",
            "distinct-content:1",
            "unknown",
        ):
            with self.subTest(rule=rule), self.assertRaises(ValueError):
                delivery_rules("software_prototype", ("noyra-check/v1:" + rule,))
        for count in ("0", "13", "2.5"):
            with self.assertRaises(ValueError):
                delivery_rules("research_note", ("noyra-check/v1:distinct-content:" + count,))

    def test_reposts_flagged_and_unaccepted_do_not_raise_distinct_count(self: Self) -> None:
        entry = {
            "usable_for_research": True,
            "accepted_for_research": True,
            "content_hash": "same",
            "excerpt": "real observation",
        }
        entries = [
            entry,
            dict(entry),
            {**entry, "content_hash": "b", "usable_for_research": False},
            {**entry, "content_hash": "c", "accepted_for_research": False},
        ]
        evidence = {"reading_archive": {"entries": entries}}
        criteria = ["noyra-check/v1:distinct-content:2"]
        with self.assertRaises(ProjectExecutionValidationError):
            _delivery_receipt("knowledge_collection", criteria, evidence, None)
        entries.append({**entry, "content_hash": "d"})
        receipt = _delivery_receipt("knowledge_collection", criteria, evidence, None)
        self.assertEqual(receipt["measurements"], {"accepted_readings": 3, "distinct_contents": 2})
        self.assertEqual(receipt["passed_indices"], [0])


if __name__ == "__main__":
    unittest.main()
