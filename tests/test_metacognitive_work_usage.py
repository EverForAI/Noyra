from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Self

from noyra.cognition import CognitionSettings, MetacognitiveControl, WorldSourceConfig
from noyra.cognition.metacognition import _Candidate, _PendingOutcome
from noyra.core import SubjectKernel
from noyra.core.types import canonical_json, content_hash


class CognitiveWorkUsageProjectionTests(unittest.TestCase):
    def setUp(self: Self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.subject_id = "Noyra-work-usage-test"
        self.now = "2026-12-14T08:00:00.000+00:00"
        self.kernel = SubjectKernel(
            Path(self.temp_dir.name) / "noyra.sqlite3",
            self.subject_id,
            content_hash({"seed": "work-usage-projection"}),
        )
        self.kernel.boot()
        self.kernel.orient()
        self.kernel.activate()
        self.control = MetacognitiveControl(
            self.kernel.database,
            self.subject_id,
            CognitionSettings(
                enabled=True,
                sources=(
                    WorldSourceConfig(
                        name="Projection", url="https://example.com", source_type="web"
                    ),
                ),
            ),
            clock=lambda: self.now,
        )

    def tearDown(self: Self) -> None:
        self.kernel.close()
        self.temp_dir.cleanup()

    def insert_call(
        self: Self,
        call_id: str,
        purpose: str,
        idempotency_key: str,
        *,
        status: str = "succeeded",
        usage: tuple[int, int] | None = (1, 1),
        cost: int | None = 1,
        estimated: bool = False,
    ) -> None:
        response: dict[str, Any] | None = None
        if usage is not None:
            response = {
                "content": "{}",
                "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
                "cost_microusd": cost,
                "attempts": 1,
            }
        with self.kernel.database.transaction() as connection:
            connection.execute(
                """INSERT INTO model_calls(
                    call_id,subject_id,provider,model,purpose,request_hash,idempotency_key,
                    status,response_json,response_hash,usage_estimated,error_code,created_at,
                    completed_at,resource_pool,resource_group_id,request_json,capture_policy_version
                ) VALUES (?,?,'fixture','model',?,?,?,?,?,?,?,NULL,?,?, 'deep',NULL,NULL,NULL)""",
                (
                    call_id,
                    self.subject_id,
                    purpose,
                    content_hash({"purpose": purpose, "call_id": call_id}),
                    idempotency_key,
                    status,
                    canonical_json(response) if response is not None else None,
                    content_hash(response) if response is not None else None,
                    int(estimated),
                    self.now,
                    self.now if status in {"succeeded", "failed", "unknown"} else None,
                ),
            )

    def insert_attempt(
        self: Self,
        call_id: str,
        number: int,
        status: str,
        usage: tuple[int, int] | None,
        cost: int | None,
        *,
        source: str = "provider",
    ) -> None:
        with self.kernel.database.transaction() as connection:
            connection.execute(
                """INSERT INTO model_attempts(
                    attempt_id,call_id,subject_id,budget_day,attempt_number,status,
                    reserved_input_tokens,reserved_output_tokens,reserved_cost_microusd,
                    input_tokens,output_tokens,cost_microusd,provider_request_id,error_code,
                    started_at,completed_at,usage_source,pricing_snapshot_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?,?,NULL)""",
                (
                    f"attempt-{call_id}-{number}",
                    call_id,
                    self.subject_id,
                    "2026-12-14",
                    number,
                    status,
                    500,
                    500,
                    100,
                    None if usage is None else usage[0],
                    None if usage is None else usage[1],
                    cost,
                    self.now,
                    self.now,
                    source,
                ),
            )

    def insert_run(self: Self, run_id: str, planner_id: str, rounds: list[dict[str, Any]]) -> None:
        with self.kernel.database.transaction() as connection:
            connection.execute(
                """INSERT INTO research_search_runs(
                    research_id,subject_id,planner_call_id,goal_id,idempotency_key,status,
                    initial_method,final_method,provider_config_id,query_hash,result_count,
                    accepted_source_ids_json,rounds_json,plan_json,plan_hash,state_hash,
                    created_at,completed_at
                ) VALUES (?,?,?,NULL,?,'accepted','model','model',NULL,?,0,'[]',?, '{}',?,?,?,?)""",
                (
                    run_id,
                    self.subject_id,
                    planner_id,
                    f"research:{run_id}",
                    content_hash(run_id),
                    canonical_json(rounds),
                    content_hash({"plan": run_id}),
                    content_hash({"run": run_id}),
                    self.now,
                    self.now,
                ),
            )

    def insert_outcome(
        self: Self,
        run_id: str,
        planner_id: str,
        rounds: list[dict[str, Any]],
    ) -> str:
        decision = self.control._commit_decision(
            _Candidate("research", "goal", "goal-one", "projection_test", 0.5, 0.5, 0.0),
            0.5,
            0.0,
        )
        self.insert_run(run_id, planner_id, rounds)
        self.control._commit_outcome(
            _PendingOutcome(
                decision.decision_id,
                "research",
                "research_run",
                run_id,
                "productive",
                250,
                "research_accepted",
                self.now,
            )
        )
        return decision.decision_id

    def test_retries_estimates_unknown_and_unrelated_work_are_separated_read_only(
        self: Self,
    ) -> None:
        planner = "planner-retry"
        self.insert_call(planner, "research_plan:4", "research-plan:4", usage=(250, 0), cost=5)
        self.insert_attempt(planner, 1, "failed", (300, 40), 4)
        # Neighboring sequences and keys just beyond the delimiter are not matches.
        self.insert_call("neighbor", "research_plan:40:x:y", f"research_reading:{planner};1")
        self.insert_call("other-plan", "research_plan:4;", f"research_reading:{planner}0:1")
        self.insert_attempt(planner, 2, "succeeded", (200, 50), 5)
        search = "search-fallback"
        self.insert_call(search, "research_model_search:4:1", "research-model:4:1")
        self.insert_attempt(search, 1, "succeeded", (10, 5), 2)
        assessment = "assessment"
        self.insert_call(
            assessment,
            "research_assessment:4:1",
            "research-assessment:4:1",
            usage=(12, 8),
            cost=3,
            estimated=True,
        )
        self.insert_attempt(assessment, 1, "succeeded", (12, 8), 3, source="estimated")
        reading = "reading-unknown"
        self.insert_call(
            reading,
            f"research_reading:{planner}:1",
            f"research_reading:{planner}:1",
            status="unknown",
            usage=None,
            cost=None,
        )
        self.insert_attempt(reading, 1, "unknown", None, None, source="unknown")
        self.insert_call("unrelated", "unrelated_workflow", "unrelated-key", usage=(999, 999))
        self.insert_attempt("unrelated", 1, "succeeded", (999, 999), 99)
        rounds = [
            {
                "round": 1,
                "search_attempts": [{"method": "model", "status": "succeeded"}],
                "attention": [{"model_call_id": reading}],
            }
        ]
        decision = self.insert_outcome("research-one", planner, rounds)
        first = self.control.work_usage(decision)
        second = self.control.work_usage(decision)
        assert first is not None and second is not None
        self.assertEqual(first, second)
        self.assertEqual(first["logical_call_count"], 4)
        self.assertEqual(first["attempt_count"], 5)
        self.assertEqual(first["retry_attempt_count"], 1)
        self.assertEqual(first["known_total_tokens"], 625)
        self.assertEqual(first["provider_usage_tokens"], 605)
        self.assertEqual(first["estimated_usage_tokens"], 20)
        self.assertEqual(first["unknown_usage_attempts"], 1)
        self.assertFalse(first["usage_complete"])
        self.assertFalse(first["cost_complete"])
        planner_cost = next(item for item in first["calls"] if item["call_id"] == planner)
        self.assertEqual(planner_cost["known_total_tokens"], 590)
        self.assertEqual(first["planner_final_tokens"], 250)
        self.assertEqual(first["planner_known_tokens"], 590)
        self.assertEqual(first["auxiliary_known_tokens"], 35)
        self.assertEqual(first["unsettled_reserved_tokens"], 1000)
        self.assertEqual(first["unsettled_reserved_cost_microusd"], 100)
        self.assertEqual(first["decision_recorded_tokens"], 250)
        self.assertEqual(first["goal_alignment"], "unbound")
        self.assertEqual(planner_cost["roles"], ["planner"])
        self.assertEqual(first["external_search_provider_uses"], 0)
        self.assertNotIn("unrelated", {item["call_id"] for item in first["calls"]})
        with self.kernel.database.connection() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM model_attempts").fetchone()[0], 6
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM metacognitive_outcomes").fetchone()[0],
                1,
            )

    def test_single_call_uses_attempt_evidence_not_a_separate_bill(self: Self) -> None:
        planner = "planner-single"
        self.insert_call(planner, "research_plan:2", "research-plan:2", usage=(250, 0), cost=6)
        self.insert_attempt(planner, 1, "succeeded", (200, 50), 6)
        decision = self.insert_outcome("research-single", planner, [])
        projection = self.control.work_usage(decision)
        assert projection is not None
        self.assertEqual(projection["logical_call_count"], 1)
        self.assertEqual(projection["attempt_count"], 1)
        self.assertEqual(projection["known_total_tokens"], 250)
        self.assertEqual(projection["known_provider_cost_microusd"], 6)
        self.assertTrue(projection["usage_complete"])
        self.assertTrue(projection["cost_complete"])
        self.assertEqual(len(projection["calls"]), 1)

    def test_project_scoped_planner_attributes_its_auxiliary_calls(self: Self) -> None:
        planner = "planner-project-scoped"
        self.insert_call(
            planner,
            "research_plan:8:project-a:phase-b",
            "research-plan:8:project-a:phase-b",
        )
        search = "project-search"
        self.insert_call(search, "research_model_search:8:1", "research-model:8:1")
        self.insert_attempt(search, 1, "succeeded", (25, 15), 2)
        assessment = "project-assessment"
        self.insert_call(assessment, "research_assessment:8:1", "research-assessment:8:1")
        rounds = [
            {
                "round": 1,
                "search_attempts": [{"method": "model", "status": "succeeded"}],
            }
        ]
        decision = self.insert_outcome("research-project-scoped", planner, rounds)

        projection = self.control.work_usage(decision)
        assert projection is not None
        self.assertEqual(projection["attribution_status"], "exact_linkage")
        self.assertEqual(projection["logical_call_count"], 3)
        self.assertEqual(projection["known_total_tokens"], 44)
        self.assertEqual(
            {item["call_id"] for item in projection["calls"]},
            {planner, search, assessment},
        )

    def test_ambiguous_shared_auxiliary_call_is_not_charged_to_either_run(self: Self) -> None:
        first_planner = "planner-first"
        second_planner = "planner-second"
        self.insert_call(
            first_planner,
            "research_plan:7:project-a:phase-a",
            "research-plan:first",
        )
        self.insert_call(
            second_planner,
            "research_plan:7:project-b:phase-b",
            "research-plan:second",
        )
        shared = "shared-search"
        self.insert_call(shared, "research_model_search:7:1", "research-model:7:1")
        self.insert_attempt(shared, 1, "succeeded", (30, 10), 2)
        self.insert_run(
            "research-first",
            first_planner,
            [{"round": 1, "search_attempts": [{"method": "model", "status": "succeeded"}]}],
        )
        self.insert_run("research-second", second_planner, [])
        decision = self.control._commit_decision(
            _Candidate("research", "goal", "goal-one", "projection_test", 0.5, 0.5, 0.0),
            0.5,
            0.0,
        )
        self.control._commit_outcome(
            _PendingOutcome(
                decision.decision_id,
                "research",
                "research_run",
                "research-first",
                "productive",
                2,
                "research_accepted",
                self.now,
            )
        )
        projection = self.control.work_usage(decision.decision_id)
        assert projection is not None
        self.assertEqual(projection["attribution_status"], "partial")
        self.assertEqual(projection["ambiguous_auxiliary_call_keys"], 1)
        self.assertNotIn(shared, {item["call_id"] for item in projection["calls"]})
        self.assertFalse(projection["usage_complete"])

    def test_reading_citation_cannot_charge_another_planner(self: Self) -> None:
        self.insert_call("own", "research_plan:9", "research-plan:9")
        self.insert_call("foreign", "research_reading:other:1", "research_reading:other:1")
        self.insert_attempt("foreign", 1, "succeeded", (800, 200), 10)
        decision = self.insert_outcome(
            "review", "own", [{"round": 1, "attention": [{"model_call_id": "foreign"}]}]
        )
        projection = self.control.work_usage(decision)
        assert projection is not None
        assert projection["attribution_status"] == "partial"
        assert [c["call_id"] for c in projection["calls"]] == ["own"]
        assert not projection["cost_complete"] and projection["auxiliary_known_tokens"] == 0

    def test_nonresearch_decision_has_no_research_usage_projection(self: Self) -> None:
        decision = self.control._commit_decision(
            _Candidate("think", "agenda", "agenda-one", "projection_test", 0.5, 0.5, 0.0),
            0.5,
            0.0,
        )
        self.assertIsNone(self.control.work_usage(decision.decision_id))


if __name__ == "__main__":
    unittest.main()
