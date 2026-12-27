import sqlite3
import unittest

from noyra.cognition.research_behavior import interest_behavior_since_review
from noyra.core.errors import IntegrityError


class ResearchBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE research_topics(subject_id TEXT, topic_id TEXT);
            CREATE TABLE goals(subject_id TEXT, goal_id TEXT, status TEXT);
            CREATE TABLE research_topic_links(
                subject_id TEXT, topic_id TEXT, target_id TEXT,
                link_type TEXT, relation TEXT
            );
            CREATE TABLE research_search_runs(
                research_id TEXT, subject_id TEXT, goal_id TEXT, created_at TEXT
            );
            CREATE TABLE outcome_evaluations(
                subject_id TEXT, source_type TEXT, source_id TEXT
            );
            INSERT INTO research_topics VALUES ('s', 't');
            INSERT INTO goals VALUES ('s', 'g', 'active');
            INSERT INTO research_topic_links VALUES ('s', 't', 'g', 'goal', 'candidate_goal');
            """
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_only_strictly_later_integrity_verified_runs_are_counted(self) -> None:
        self.db.executemany(
            "INSERT INTO research_search_runs VALUES(?,?,?,?)",
            [
                ("same-time", "s", "g", "2026-12-01T00:00:00Z"),
                ("later", "s", "g", "2026-12-01T00:00:01Z"),
            ],
        )

        def verify(
            _db: sqlite3.Connection, _subject: str, row: sqlite3.Row
        ) -> list[dict[str, str]]:
            if row["research_id"] == "later":
                return [{"observation_id": "o"}]
            raise IntegrityError("invalid research receipt")

        result = interest_behavior_since_review(self.db, "s", "t", "2026-12-01T00:00:00Z", verify)
        self.assertEqual(result["behavior_state"], "verified_reading_observed")
        self.assertEqual(result["research_run_count"], 1)
        self.assertEqual(result["integrity_verified_run_count"], 1)
        self.assertEqual(result["verified_reading_count"], 1)
        self.assertFalse(result["no_action_is_not_disinterest"])

    def test_bounded_interval_excludes_equal_time_and_later_runs(self) -> None:
        self.db.executemany(
            "INSERT INTO research_search_runs VALUES(?,?,?,?)",
            [
                ("at-start", "s", "g", "2026-12-01T00:00:00Z"),
                ("within", "s", "g", "2026-12-01T00:00:01Z"),
                ("at-end", "s", "g", "2026-12-01T00:00:02Z"),
                ("after", "s", "g", "2026-12-01T00:00:03Z"),
            ],
        )
        result = interest_behavior_since_review(
            self.db,
            "s",
            "t",
            "2026-12-01T00:00:00Z",
            lambda *_: [{"observation_id": "o"}],
            observed_until="2026-12-01T00:00:02Z",
        )
        self.assertEqual(result["research_run_count"], 1)
        self.assertEqual(result["verified_reading_count"], 1)
        self.assertEqual(result["observed_until"], "2026-12-01T00:00:02Z")

    def test_non_increasing_review_interval_is_not_attributed(self) -> None:
        result = interest_behavior_since_review(
            self.db,
            "s",
            "t",
            "2026-12-01T00:00:01Z",
            lambda *_: self.fail("ambiguous interval must not verify runs"),
            observed_until="2026-12-01T00:00:01Z",
        )
        self.assertEqual(result["behavior_state"], "ambiguous_review_time_order")

    def test_research_run_sample_discloses_truncation(self) -> None:
        self.db.executemany(
            "INSERT INTO research_search_runs VALUES(?,?,?,?)",
            [
                (f"run-{index:02d}", "s", "g", f"2026-12-01T00:00:{index:02d}Z")
                for index in range(26)
            ],
        )
        result = interest_behavior_since_review(
            self.db,
            "s",
            "t",
            "2026-12-01T00:00:00Z",
            lambda *_: None,
        )
        self.assertEqual(result["research_run_count"], 24)
        self.assertTrue(result["research_run_sample_truncated"])

    def test_outcome_evaluations_are_counted_by_distinct_research_run(self) -> None:
        self.db.execute(
            "INSERT INTO research_search_runs VALUES(?,?,?,?)",
            ("run", "s", "g", "2026-12-01T00:00:01Z"),
        )
        self.db.executemany(
            "INSERT INTO outcome_evaluations VALUES(?,?,?)",
            [("s", "research", "run"), ("s", "research", "run")],
        )
        result = interest_behavior_since_review(
            self.db,
            "s",
            "t",
            "2026-12-01T00:00:00Z",
            lambda *_: None,
        )
        self.assertEqual(result["evaluated_run_count"], 1)
        self.assertEqual(result["behavior_state"], "research_outcome_evaluated")

    def test_goal_link_overflow_is_not_partially_attributed(self) -> None:
        self.db.execute("DELETE FROM goals")
        self.db.execute("DELETE FROM research_topic_links")
        for index in range(13):
            goal_id = f"g{index}"
            topic_id = f"t{index}"
            self.db.execute("INSERT INTO goals VALUES ('s', ?, 'active')", (goal_id,))
            self.db.execute("INSERT INTO research_topics VALUES ('s', ?)", (topic_id,))
            self.db.execute(
                "INSERT INTO research_topic_links VALUES ('s', ?, ?, 'goal', 'candidate_goal')",
                ("t", goal_id),
            )
        result = interest_behavior_since_review(
            self.db, "s", "t", "2026-12-01T00:00:00Z", lambda *_: []
        )
        self.assertEqual(result["behavior_state"], "excessive_linked_goal_evidence")
        self.assertEqual(result["linked_goal_count"], 13)

    def test_ambiguous_topic_goal_binding_fails_closed(self) -> None:
        self.db.execute("INSERT INTO research_topics VALUES ('s', 't2')")
        self.db.execute(
            "INSERT INTO research_topic_links VALUES ('s', 't2', 'g', 'goal', 'candidate_goal')"
        )
        result = interest_behavior_since_review(
            self.db, "s", "t", "2026-12-01T00:00:00Z", lambda *_: []
        )
        self.assertEqual(result["behavior_state"], "insufficient_topic_specific_run_evidence")
        self.assertEqual(result["linked_goal_count"], 1)

    def test_no_observed_action_is_not_interpreted_as_disinterest(self) -> None:
        result = interest_behavior_since_review(
            self.db, "s", "t", "2026-12-01T00:00:00Z", lambda *_: []
        )
        self.assertEqual(result["behavior_state"], "no_post_review_research_observed")
        self.assertTrue(result["no_action_is_not_disinterest"])


if __name__ == "__main__":
    unittest.main()
