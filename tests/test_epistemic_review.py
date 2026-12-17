from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Self

from noyra.cognition import (
    CognitionSettings,
    EpistemicReview,
    MetacognitiveControl,
    WorldSourceConfig,
)
from noyra.core import SubjectKernel
from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash
from noyra.mind import BeliefStore
from noyra.model import (
    BudgetLimits,
    FakeProvider,
    ModelGateway,
    ModelLedger,
    ModelUsage,
    ProviderResponse,
)
from noyra.world import (
    FetchedDocument,
    ObservationStore,
    PredictionProposal,
    PredictionStore,
    SourceRegistry,
)
from noyra.world.errors import WorldStateConflictError
from noyra.world.types import ObservationRecord


class EpistemicReviewTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self: Self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.subject_id = "Noyra-epistemic-test"
        self.kernel = SubjectKernel(
            Path(self.temp_dir.name) / "noyra.sqlite3",
            self.subject_id,
            content_hash({"seed": "epistemic-test"}),
        )
        self.kernel.boot()
        self.kernel.orient()
        self.kernel.activate()
        self.clock_value = "2026-08-12T12:00:00.000+00:00"
        self.source = SourceRegistry(self.kernel.database).register(
            self.subject_id,
            "Evidence source",
            "https://example.com/evidence",
            "news",
            trust_score=0.8,
            status="active",
        )

    def tearDown(self: Self) -> None:
        self.kernel.close()
        self.temp_dir.cleanup()

    def settings(self: Self) -> CognitionSettings:
        return CognitionSettings(
            enabled=True,
            sources=(
                WorldSourceConfig(
                    name="Evidence source",
                    url="https://example.com/evidence",
                    source_type="news",
                    trust_score=0.8,
                ),
            ),
            max_epistemic_review_model_calls_per_day=4,
            max_belief_confidence_delta=0.15,
        )

    def observation(self: Self, label: str, *, analyzed: bool = True) -> ObservationRecord:
        content = f"Analyzed evidence {label}."
        record = ObservationStore(self.kernel.database).record(
            self.subject_id,
            self.source.source_id,
            FetchedDocument(
                url=self.source.url,
                title=label,
                content=content,
                content_hash=content_hash(content),
                media_type="text/plain",
                injection_signals=(),
                etag=None,
                last_modified=None,
                fetched_at=self.clock_value,
            ),
        )[0]
        if analyzed:
            record = ObservationStore(self.kernel.database).mark(
                record.observation_id, "analyzed", subject_id=self.subject_id
            )
        return record

    def gateway(self: Self, proposal: Mapping[str, object]) -> ModelGateway:
        provider = FakeProvider(
            [
                ProviderResponse(
                    content=json.dumps(proposal),
                    usage=ModelUsage(100, 50),
                    finish_reason="stop",
                )
            ]
        )
        return ModelGateway(
            provider,
            ModelLedger(self.kernel.database),
            model="epistemic-model",
            limits=BudgetLimits(20, 100_000, 100_000, 1_000_000),
        )

    async def no_change_review(self: Self) -> EpistemicReview:
        self.observation("integrity")
        proposal = {
            "summary": "The analyzed evidence does not justify a state change.",
            "belief_revisions": [],
            "prediction_resolutions": [],
        }
        review = EpistemicReview(
            self.kernel.database,
            self.subject_id,
            self.gateway(proposal),
            self.settings(),
            clock=lambda: self.clock_value,
        )
        self.assertEqual(await review.run_due(), "epistemic_review_no_change")
        return review

    async def test_revises_belief_and_resolves_due_prediction_from_analyzed_evidence(
        self: Self,
    ) -> None:
        original = self.observation("original")
        counter = self.observation("counter")
        belief = BeliefStore(self.kernel.database).create(
            self.subject_id,
            "The measured pattern will remain stable.",
            confidence=0.7,
            scope="public evidence",
            supporting_event_ids=(original.event_id,),
        )
        prediction = PredictionStore(
            self.kernel.database, clock=lambda: "2026-08-10T00:00:00.000+00:00"
        ).create(
            self.subject_id,
            PredictionProposal(
                statement="The pattern will remain stable by August 12.",
                probability=0.7,
                target_at="2026-08-12T00:00:00+00:00",
                resolution_criteria="Analyzed evidence reports instability.",
            ),
            evidence_observation_ids=(original.observation_id,),
        )
        proposal = {
            "summary": "Counterevidence lowers confidence and settles the due forecast.",
            "belief_revisions": [
                {
                    "belief_id": belief.belief_id,
                    "disposition": "weaken",
                    "proposition": belief.proposition,
                    "confidence": 0.58,
                    "supporting_observation_ids": [],
                    "counter_observation_ids": [counter.observation_id],
                    "reason": "The analyzed counterevidence reports instability.",
                }
            ],
            "prediction_resolutions": [
                {
                    "prediction_id": prediction.prediction_id,
                    "disposition": "resolve_false",
                    "evidence_observation_ids": [counter.observation_id],
                    "rationale": "The resolution criterion is directly contradicted.",
                }
            ],
        }
        review = EpistemicReview(
            self.kernel.database,
            self.subject_id,
            self.gateway(proposal),
            self.settings(),
            clock=lambda: self.clock_value,
        )
        self.assertEqual(await review.run_due(), "epistemic_review_committed")
        self.assertAlmostEqual(
            BeliefStore(self.kernel.database).get(belief.belief_id).confidence, 0.58
        )
        resolved = PredictionStore(self.kernel.database).get(prediction.prediction_id)
        self.assertEqual(resolved.outcome, False)
        from noyra.core.goal_shadow import _reviews
        from noyra.core.runtime_observation import RuntimeObserver

        path = self.kernel.database.path
        shadow = RuntimeObserver(path, path.parent, self.subject_id).snapshot(
            cognition_enabled=True, interval_seconds=30
        )["goal_shadow"]
        self.assertEqual(shadow["subject_calibration"]["resolved"], 1)
        self.assertEqual(shadow["subject_calibration"]["mean_brier"], 0.49)
        self.assertEqual(shadow["subject_calibration"]["mean_bias"], 0.7)
        with self.kernel.database.read_transaction() as connection:
            _, counters, truncated = _reviews(connection, self.subject_id, float("inf"))
        self.assertFalse(truncated)
        self.assertEqual(counters, {counter.observation_id})
        self.assertAlmostEqual(resolved.brier_score or 0, 0.49)
        latest = review.latest()
        assert latest is not None
        self.assertEqual(latest.status, "committed")
        self.assertEqual(latest.applied_belief_ids, (belief.belief_id,))

    async def test_rejects_unanalyzed_evidence_and_excessive_confidence_change(self: Self) -> None:
        analyzed = self.observation("analyzed")
        pending = self.observation("pending", analyzed=False)
        belief = BeliefStore(self.kernel.database).create(
            self.subject_id,
            "A bounded belief.",
            confidence=0.5,
            scope="test",
            supporting_event_ids=(analyzed.event_id,),
        )
        proposal = {
            "summary": "Invalid model proposal.",
            "belief_revisions": [
                {
                    "belief_id": belief.belief_id,
                    "disposition": "strengthen",
                    "proposition": belief.proposition,
                    "confidence": 0.9,
                    "supporting_observation_ids": [pending.observation_id],
                    "counter_observation_ids": [],
                    "reason": "Invalid evidence.",
                }
            ],
            "prediction_resolutions": [],
        }
        review = EpistemicReview(
            self.kernel.database,
            self.subject_id,
            self.gateway(proposal),
            self.settings(),
            clock=lambda: self.clock_value,
        )
        self.assertEqual(await review.run_due(), "epistemic_review_rejected")
        self.assertEqual(
            BeliefStore(self.kernel.database).get(belief.belief_id).current_revision, 1
        )

    def test_trigger_remains_visible_in_full_window(self: Self) -> None:
        ids = {self.observation(str(i)).observation_id for i in range(25)}
        review = EpistemicReview(
            self.kernel.database,
            self.subject_id,
            self.gateway({}),
            self.settings(),
            clock=lambda: self.clock_value,
        )
        context = review._context()
        assert context is not None
        self.assertEqual(context.trigger_observation_id, min(ids))
        self.assertEqual(set(context.eligible_observations), {min(ids), *sorted(ids)[-23:]})
        payload = json.loads(context.serialized)
        self.assertEqual(len(payload["analyzed_observations"]), 24)
        self.assertIn(min(ids), {r["observation_id"] for r in payload["analyzed_observations"]})

    def test_elapsed_prediction_replay_requires_original_evidence(self: Self) -> None:
        first, second = self.observation("first"), self.observation("second")
        store = PredictionStore(self.kernel.database, clock=lambda: self.clock_value)
        proposal = PredictionProposal(
            statement="A due test prediction.",
            probability=0.5,
            target_at="2026-08-13T00:00:00+00:00",
            resolution_criteria="Analyzed evidence settles it.",
        )

        def create(key: str, observation: ObservationRecord) -> str:
            return store.create(
                self.subject_id,
                proposal,
                evidence_observation_ids=(observation.observation_id,),
                idempotency_key=key,
            ).prediction_id

        original = create("original", first)
        self.clock_value = "2026-08-14T00:00:00.000+00:00"
        self.assertEqual(create("original", first), original)
        with self.assertRaises(WorldStateConflictError):
            create("original", second)
        with self.assertRaises(ValueError):
            create("fresh", second)
        self.assertEqual(len(store.reviews(original)), 1)

    def test_creation_deadline_is_enforced_at_storage_precision_even_on_recovery(
        self: Self,
    ) -> None:
        oid = self.observation("deadline").observation_id
        store = PredictionStore(self.kernel.database, clock=lambda: self.clock_value)
        earlier = self.clock_value
        proposal = PredictionProposal(
            statement="Bounded forecast",
            probability=0.4,
            target_at="2026-08-13T08:00:00+08:00",
            resolution_criteria="Verified report",
        )

        def create(key: str, item: PredictionProposal = proposal) -> str:
            return store.create(
                self.subject_id,
                item,
                evidence_observation_ids=(oid,),
                idempotency_key=key,
                validation_time=earlier,
            ).prediction_id

        first = create("existing")
        utc = proposal.model_copy(update={"target_at": "2026-08-13T00:00:00Z"})
        self.assertEqual(create("existing", utc), first)
        for now in ("2026-08-13T00:00:00Z", "2026-08-14T00:00:00Z"):
            self.clock_value = now
            self.assertEqual(create("existing", utc), first)
            with self.assertRaisesRegex(ValueError, "future"):
                create("new")
            with self.assertRaisesRegex(ValueError, "future"):
                create(
                    "fraction",
                    proposal.model_copy(update={"target_at": "2026-08-13T00:00:00.000999Z"}),
                )
            with self.assertRaises(WorldStateConflictError):
                create("existing", proposal.model_copy(update={"statement": "Other"}))
        resolved = store.resolve(
            first, outcome=False, evidence_observation_ids=(oid,), rationale="settled"
        )
        self.assertEqual(create("existing"), first)
        self.assertEqual(store.get(first), resolved)
        self.assertEqual(len(store.reviews(first)), 2)
        self.assertEqual(store.due(self.subject_id), [])

    def test_prediction_resolution_requires_analyzed_observation(self: Self) -> None:
        pending = self.observation("pending", analyzed=False)
        store = PredictionStore(self.kernel.database, clock=lambda: "2026-08-10T00:00:00.000+00:00")
        prediction = store.create(
            self.subject_id,
            PredictionProposal(
                statement="A due test prediction.",
                probability=0.5,
                target_at="2026-08-11T00:00:00+00:00",
                resolution_criteria="Analyzed evidence settles it.",
            ),
            evidence_observation_ids=(pending.observation_id,),
        )
        due_store = PredictionStore(self.kernel.database, clock=lambda: self.clock_value)
        with self.assertRaises(WorldStateConflictError):
            due_store.resolve(
                prediction.prediction_id,
                outcome=False,
                evidence_observation_ids=(pending.observation_id,),
                rationale="Unanalyzed evidence is insufficient.",
            )

    async def test_metacognitive_integrity_covers_epistemic_review_json(self: Self) -> None:
        review = await self.no_change_review()
        self.assertEqual(review.verify_integrity(), 1)
        control = MetacognitiveControl(
            self.kernel.database,
            self.subject_id,
            self.settings(),
            clock=lambda: self.clock_value,
        )
        self.assertEqual(control.verify_integrity()["epistemic_review_runs"], 1)
        with self.kernel.database.transaction() as connection:
            connection.execute("DROP TRIGGER prevent_epistemic_review_update")
            row = connection.execute(
                "SELECT review_id, proposal_json FROM epistemic_review_runs"
            ).fetchone()
            connection.execute(
                "UPDATE epistemic_review_runs SET proposal_json = ? WHERE review_id = ?",
                (row["proposal_json"].encode("utf-8"), row["review_id"]),
            )
        with self.assertRaises(IntegrityError):
            control.verify_integrity()

    async def test_epistemic_integrity_rejects_matching_hash_invalid_status(self: Self) -> None:
        review = await self.no_change_review()
        latest = review.latest()
        assert latest is not None
        invalid_state: dict[str, object] = {
            "model_call_id": latest.model_call_id,
            "status": "committed",
            "trigger_observation_id": latest.trigger_observation_id,
            "belief_ids": [],
            "prediction_ids": [],
            "summary": latest.summary,
        }
        with self.kernel.database.transaction() as connection:
            connection.execute("DROP TRIGGER prevent_epistemic_review_update")
            connection.execute(
                "UPDATE epistemic_review_runs SET status = 'committed', state_hash = ? "
                "WHERE review_id = ?",
                (content_hash(invalid_state), latest.review_id),
            )
        with self.assertRaises(IntegrityError):
            review.verify_integrity()


if __name__ == "__main__":
    unittest.main()
