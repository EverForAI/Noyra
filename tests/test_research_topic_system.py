from __future__ import annotations

import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from noyra.cognition.growth import growth_snapshot
from noyra.cognition.research_history import _cost, research_history
from noyra.cognition.research_report import ResearchReportStore
from noyra.cognition.settings import CognitionSettings
from noyra.cognition.topic_system import ResearchTopicStore, fingerprint, normalize_question
from noyra.core import SubjectKernel
from noyra.core.errors import IntegrityError, NotFoundError
from noyra.core.types import content_hash


def case() -> tuple[tempfile.TemporaryDirectory[str], SubjectKernel]:
    temp = tempfile.TemporaryDirectory()
    kernel = SubjectKernel(Path(temp.name) / "noyra.sqlite3", "topic-test", content_hash("topic"))
    kernel.boot()
    kernel.orient()
    kernel.activate()
    return temp, kernel


def test_topic_is_deduplicated_and_rejects_missing_or_foreign_targets() -> None:
    temp, kernel = case()
    try:
        store = ResearchTopicStore(
            kernel.database, "topic-test", clock=lambda: "2026-12-25T00:00:00+00:00"
        )
        first = store.ensure_from_question("  Why do readings drift? ")
        second = store.ensure_from_question("WHY do readings drift。")
        assert first.topic_id == second.topic_id
        assert not store.candidate_ready(first.topic_id)
        with pytest.raises(ValueError):
            store.ensure_from_question(" ?!")
        with pytest.raises(IntegrityError):
            ResearchTopicStore(kernel.database, "other").withdraw(first.topic_id, "wrong subject")
        with kernel.database.transaction() as db:
            with pytest.raises(IntegrityError):
                store._link(db, first.topic_id, "observation", "missing", "reviewed")
            with pytest.raises(IntegrityError):
                store.bind_goal(db, first.topic_id, "missing")
        assert store.list() == [first]
        assert store.verify_integrity() == 1
    finally:
        kernel.close()
        temp.cleanup()


def test_topic_lifecycle_does_not_reopen_terminal_or_mutate_history() -> None:
    temp, kernel = case()
    try:
        store = ResearchTopicStore(kernel.database, "topic-test")
        record = store.ensure_from_question("Is this testable?")
        settings = CognitionSettings()
        before = store.dossier(record.topic_id, settings)["research_report"]
        assert before["status"] == "awaiting_comparison"
        assert not before["sources"] and not before["current_findings"]
        first_version = store.snapshot_report(record.topic_id, settings)
        assert first_version["report_id"]
        assert first_version["report_hash"] == before["report_hash"]
        assert len(store.report_versions(record.topic_id)) == 1
        assert store.report_versions(record.topic_id)[0]["status"] == "awaiting_comparison"
        assert store.pending_report_reassessments(record.topic_id) == []
        assert (
            store.snapshot_report(record.topic_id, settings)["report_id"]
            == first_version["report_id"]
        )
        store.withdraw(record.topic_id, "insufficient evidence")
        after = store.dossier(record.topic_id, settings)["research_report"]
        assert after["status"] == "withdrawn" and not after["current_findings"]
        second_version = store.snapshot_report(record.topic_id, settings)
        assert second_version["report_id"] != first_version["report_id"]
        assert [v["status"] for v in store.report_versions(record.topic_id)] == [
            "awaiting_comparison",
            "withdrawn",
        ]
        with pytest.raises(IntegrityError):
            store.verify_report(record.topic_id, settings, before)
        with pytest.raises(IntegrityError):
            store.withdraw(record.topic_id, "duplicate withdrawal")
        assert store.ensure_from_question(record.question).status == "withdrawn"
        with (
            pytest.raises(sqlite3.IntegrityError, match="append-only"),
            kernel.database.transaction() as db,
        ):
            db.execute("UPDATE research_topic_revisions SET reason='rewritten'")
        assert store.verify_integrity() == 1
    finally:
        kernel.close()
        temp.cleanup()


def test_normalization_keeps_distinct_questions_distinct() -> None:
    assert normalize_question(" Why   do readings drift?! ") == "why do readings drift"
    assert fingerprint("s", "a") != fingerprint("s", "b")


def test_topic_lineage_is_conservative_and_atomic() -> None:
    from unittest.mock import patch

    temp, kernel = case()
    try:
        db = kernel.database
        store = ResearchTopicStore(db, "topic-test")
        main = store.ensure_from_question("Why do tidal gauges drift?")
        alias = store.ensure_from_question("What is the reason that tidal gauges drift?")
        assert main == alias
        assert (
            store.ensure_from_question("Why do tidal gauges NOT drift?").topic_id != main.topic_id
        )
        assert (
            store.ensure_from_question("Why do tidal gauges drift 2 meters?").topic_id
            != main.topic_id
        )
        assert {kind for _, kind, _ in store.lineage(main.topic_id)} == {"merge", "related"}
        zh = store.ensure_from_question("为何海洋温度变化?")
        assert zh == store.ensure_from_question("为什么海洋温度变化?")
        assert zh != store.ensure_from_question("为什么海洋温度不变化?")
        assert zh != store.ensure_from_question("为什么海洋温度变化3度?")
        before = store.list()
        for invalid in (
            "What drives tides and currents?",
            "Why do waves change? Why do waves change?",
        ):
            with pytest.raises(ValueError):
                store.split(invalid)
        compound = "How do river currents change? What drives ocean salinity?"
        with (
            patch.object(store, "_edge", side_effect=RuntimeError("interrupt")),
            pytest.raises(RuntimeError),
        ):
            store.split(compound)
        assert store.list() == before
        children = store.split(compound)
        parent = store.ensure_from_question(compound)
        assert parent.status == "evolving" and len(children) == 2
        assert {t for _, kind, t in store.lineage(parent.topic_id) if kind == "split"} == {
            c.topic_id for c in children
        }
        reopened = ResearchTopicStore(db, "topic-test")
        assert reopened.split(compound) == children
        assert reopened.ensure_from_question("What is the reason that tidal gauges drift?") == main
        with pytest.raises(IntegrityError):
            ResearchTopicStore(db, "other").lineage(parent.topic_id)
        with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.transaction() as conn:
            conn.execute("DELETE FROM research_topic_edges")
        with db.connection() as conn:
            for table in ("goals", "actions", "model_calls"):
                assert not conn.execute(f"SELECT 1 FROM {table}").fetchone()
        assert reopened.verify_integrity() == len(store.list())
    finally:
        kernel.close()
        temp.cleanup()


@pytest.mark.parametrize("version", [131, 132, 135, 137])
def test_topic_migration_rollback_and_retry(tmp_path: Path, version: int) -> None:
    from unittest.mock import patch

    from noyra.core import database
    from noyra.core.database import Database
    from noyra.core.identity import IdentityStore

    path = tmp_path / "upgrade.db"
    with patch.object(database, "CURRENT_SCHEMA_VERSION", version):
        old = Database(path, strict_schema_contract=True)
        IdentityStore(old).ensure("topic-test", content_hash("topic"))
        if version == 132:
            from noyra.cognition.topic_system import ensure_topic_connection

            with old.transaction() as conn:
                before = ensure_topic_connection(
                    conn,
                    "topic-test",
                    "What changes ocean salinity?",
                    now="2026-01-01T00:00:00+00:00",
                )
    execute = Database._execute_sql_script

    def interrupt(c: sqlite3.Connection, script: str) -> None:
        execute(c, script)
        if script == database.MIGRATIONS[version + 1]:
            raise RuntimeError("interrupted upgrade")

    with (
        patch.object(Database, "_execute_sql_script", side_effect=interrupt),
        pytest.raises(RuntimeError, match="interrupted upgrade"),
    ):
        Database(path)
    old.assert_schema_contract()
    upgraded = Database(path, strict_schema_contract=True)
    topics = ResearchTopicStore(upgraded, "topic-test")
    assert topics.verify_integrity() == int(version == 132)
    if version == 132:
        assert topics.list() == [before]
    children = topics.split("What changes ocean salinity? Why do river gauges drift?")
    assert len(children) == 2
    reopened = ResearchTopicStore(Database(path, strict_schema_contract=True), "topic-test")
    assert reopened.verify_integrity() == 3
    assert reopened.list() == topics.list()


def test_research_delivery_requires_real_reviewed_citations_and_is_idempotent() -> None:
    report = {
        "format": "noyra-research-report/v1",
        "report_id": "rreport-1",
        "report_hash": "a" * 64,
        "status": "reviewed",
        "invalidated_events": [],
        "sources": {
            "event-a": {"content_hash": "1" * 64, "issues": []},
            "event-b": {"content_hash": "2" * 64, "issues": []},
        },
        "history": [{"findings": []}],
        "current_findings": [],
    }
    receipt = ResearchReportStore.delivery_receipt(report, ("noyra-check/v1:distinct-content:2",))
    assert receipt["format"] == "noyra-research-delivery/v1"
    assert receipt["measurements"]["distinct_contents"] == 2
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(
            {**report, "status": "requires_reassessment"},
            ("noyra-check/v1:distinct-content:2",),
        )
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(
            {**report, "sources": {"event-a": {"content_hash": "1" * 64, "issues": ["stale"]}}},
            ("noyra-check/v1:distinct-content:1",),
        )


def test_growth_is_private_scoped_and_read_only_with_adjacent_windows() -> None:
    temp, kernel = case()
    try:
        end = datetime(2026, 12, 1, tzinfo=UTC)
        stamp = end.isoformat()
        store = ResearchTopicStore(kernel.database, "topic-test", clock=lambda: stamp)
        for days in (61, 60, 30, 0):
            stamp = (end - timedelta(days=days)).isoformat()
            topic = store.ensure_from_question(f"private question {days}?")
        with kernel.database.transaction() as db:
            store.defer(db, topic.topic_id, "private reason")
        with kernel.database.connection() as db:
            index = research_history(kernel.database, "topic-test")
            with pytest.raises(NotFoundError):
                research_history(kernel.database, "other", index["items"][0]["ref"])
            before = db.total_changes
            data = growth_snapshot(db, "topic-test", end, float("inf"))
            for key in (
                "topics",
                "exploration",
                "reading",
                "results",
                "interests",
                "efficiency",
                "corrections",
            ):
                assert data[key]["status"] == "ok", key
            assert data["topics"]["new"] == [1, 1]
            assert data["topics"]["reasons"] == {"other": 1}
            assert "private" not in str(data) and topic.topic_id not in str(data)
            assert growth_snapshot(db, "other", end, float("inf"))["topics"]["recent"] == []
            assert growth_snapshot(db, "topic-test", end, 0)["reading"] == {"status": "unavailable"}
            assert before == db.total_changes
    finally:
        kernel.close()
        temp.cleanup()


def test_growth_cost_is_scoped_counts_retries_and_degrades_independently() -> None:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
            CREATE TABLE events(event_id,subject_id,event_type,source,privacy_level,
                payload_archive_key,payload_json,payload_hash);
            CREATE TABLE model_calls(call_id,subject_id,purpose,created_at,status,usage_estimated);
            CREATE TABLE model_attempts(call_id,subject_id,status,usage_source,
                pricing_snapshot_json,cost_microusd);
            CREATE TABLE observations(observation_id,subject_id,status,injection_signals_json,
                content_hash);
            INSERT INTO observations VALUES ('page','s','analyzed','[]','body');
            INSERT INTO model_calls VALUES
                ('a','s','world_cognition:page','2026-11-01T00:00:00Z','succeeded',0),
                ('b','s','world_cognition:page','2026-11-02T00:00:00Z','succeeded',1),
                ('c','s','world_cognition:other','2026-10-31T23:59:59Z','failed',0),
                ('d','s','world_cognition:page','2026-12-01T00:00:00Z','succeeded',1);
            INSERT INTO model_attempts VALUES
                ('a','s','failed','provider','{"status":"priced"}',4),
                ('a','s','succeeded','provider','{"status":"priced"}',6),
                ('a','other','succeeded','provider','{"status":"priced"}',800),
                ('b','s','succeeded','estimated','{"status":"priced"}',5),
                ('c','s','failed','provider','{"status":"unknown"}',0);
        """)
        end = datetime(2026, 12, 1, tzinfo=UTC)
        metrics = growth_snapshot(db, "s", end, float("inf"))
        assert metrics["efficiency"] == dict(
            status="ok",
            calls=[1, 2],
            cost=[0, 15],
            estimated=[0, 1],
            missing=[1, 0],
            outputs=[0, 1],
            verified=[0, 0],
            unverified=[0, 2],
        )
        assert metrics["reading"] == {"status": "unavailable"}
        db.executescript("""
            INSERT INTO model_calls VALUES
                ('rev','s','review','2026-11-03T00:00:00Z','succeeded',0);
            INSERT INTO model_attempts VALUES
                ('rev','s','succeeded','provider','{"status":"priced"}',3);
        """)
        usage = _cost(
            db,
            "s",
            dict(
                search_history=[],
                sources={"one": {"observation_id": "page"}, "two": {"observation_id": "page"}},
                history=[dict(call_id="rev", reviewed_at="2026-11-03T12:00:00Z")],
            ),
        )
        assert usage["known_microusd"] == dict(search=0, reading=15, review=3)
        assert usage["total_microusd"] == 18 and usage["estimated"] == 1
        assert usage["calls"] == 3 and usage["attempts"] == 4
        db.executemany(
            "INSERT INTO model_attempts VALUES ('a','s','failed','provider',NULL,0)", [()] * 2049
        )
        assert growth_snapshot(db, "s", end, float("inf"))["efficiency"] == {"status": "limited"}
    finally:
        db.close()


@pytest.mark.parametrize(
    "shared,matched,expected", [(False, True, True), (True, True, False), (False, False, False)]
)
def test_history_direction_needs_distinct_origins_and_shared_concepts(
    shared: bool, matched: bool, expected: bool
) -> None:
    from contextlib import closing
    from unittest.mock import patch

    from noyra.cognition.research_history import _connections

    current = dict(
        related_revisions=["rev"], shared_origin_signal=False, repeated_origin_signal=False
    )
    prior = dict(
        question="Ocean salinity response?",
        claims=[
            dict(
                revision_id="rev",
                proposition="feedback control" if matched else "unrelated phenomenon",
                origins=["same" if shared else "different"],
            )
        ],
    )
    with (
        closing(sqlite3.connect(":memory:")) as db,
        patch(
            "noyra.cognition.inquiry.materials",
            return_value={"event": dict(origins=["same"], proposition="feedback control circuit")},
        ),
        patch("noyra.cognition.inquiry.related_materials", return_value=[prior]),
    ):
        result = _connections(db, "s", "agenda", "Electronic circuit stability?", current)
        assert result[0]["direction_hint"] is expected
        assert _connections(db, "s", "agenda", "Electronic circuit stability?", None) == []
        assert (
            _connections(
                db,
                "s",
                "agenda",
                "Electronic circuit stability?",
                dict(current, related_revisions=[]),
            )
            == []
        )
