from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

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


@pytest.mark.parametrize("version", [131, 132, 135, 137, 138, 139, 140])
def test_topic_migration_rollback_and_retry(tmp_path: Path, version: int) -> None:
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
        # The call exactly at end must not consume one of the 2048 slots.
        extra = "INSERT INTO model_attempts VALUES ('a','s','failed','provider',NULL,0)"
        db.executemany(extra, [()] * 2044)
        at_cap = growth_snapshot(db, "s", end, float("inf"))["efficiency"]
        assert at_cap["calls"] == [1, 2] and at_cap["outputs"] == [0, 1]
        assert at_cap["missing"] == [1, 2044]
        db.execute(extra)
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


@pytest.mark.parametrize(
    "question",
    [
        "AI 与 GPU\uff1f",
        "AI vs GPU?",
        "Как меняется климат?",
        "あめりかのけいざい",
        "AI芯片与GPU",
        "Python 3.12",
        "\uff24\uff2e\uff21 和 RNA\uff1f",
    ],
)
def test_specific_multilingual_signals(question: str) -> None:
    from noyra.cognition.discovery import unread_lead

    assert unread_lead([("same", question)], question, "") == "same"


def test_grammar_is_not_evidence_and_rank_is_stable() -> None:
    from noyra.cognition.discovery import topic_terms, unread_lead
    from noyra.cognition.topic_policy import similarity

    q = "为什么海水是咸的\uff1f"
    other = "为什么星星会发光\uff1f"
    assert not topic_terms(q) & topic_terms(other)
    assert similarity(q, other) == 0
    assert unread_lead([("wrong", other)], q, "") is None
    assert unread_lead([("wrong", "Python 3.11")], "Python 3.12", "") is None
    assert unread_lead([("wrong", "AI vs CPU")], "AI vs GPU", "") is None
    assert unread_lead([("wrong", "\uff01\uff1f 为什么 如何")], "为什么 如何\uff1f", "") is None
    assert unread_lead([("right", "海水盐度与蒸发")], "海水蒸发如何影响盐度\uff1f", "") == "right"
    candidates = [("weak", "AI GPU"), ("right", "AI GPU inference")]
    for rows in (candidates, candidates[::-1]):
        assert unread_lead(rows, "AI GPU inference", "") == "right"
    assert unread_lead([("one", "AI GPU"), ("two", "AI GPU")], "AI GPU", "") == "one"
    assert fingerprint("s", "AI vs GPU?") != fingerprint("s", "GPU vs AI?")
    assert fingerprint("s", "Is X true?") != fingerprint("s", "Is X not true?")


def test_discovery_revisits_older_questions_and_readings_across_restarts(tmp_path: Path) -> None:
    """Exercise production selectors against a dense queue, without constructing model calls."""
    from contextlib import closing

    from noyra.cognition.research_topics import DiscoveryPages, _seeds, follow_up
    from noyra.core.database import MIGRATIONS

    path = tmp_path / "pages.db"
    now = "2026-01-01T00:00:00+00:00"
    question = "AI versus GPU inference?"
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.executescript(
            """
        CREATE TABLE schema_meta(key,value);
        INSERT INTO schema_meta VALUES('schema_version','139');
        CREATE TABLE subject_identity(subject_id PRIMARY KEY);
        INSERT INTO subject_identity VALUES('s'),('other');
        CREATE TABLE thought_agenda_items(subject_id,agenda_id,source_type,source_id,
                                          status,updated_at);
        CREATE TABLE thought_episodes(subject_id,agenda_id,thought_id,disposition,next_question,
                                      created_goal_id,created_at);
        CREATE TABLE research_topics(subject_id,topic_id,normalized_question,question,status,
                                     updated_at,fingerprint);
        CREATE TABLE research_topic_links(subject_id,topic_id,link_type,relation,target_id);
        CREATE TABLE research_topic_edges(subject_id,source_id,target_id,kind,reason);
        CREATE TABLE observations(subject_id,source_id,event_id,content_hash,title,content,
                                  fetched_at,content_archive_key,status,injection_signals_json,
                                  canonical_url);
        CREATE TABLE world_sources(subject_id,source_id,url,status);
        CREATE TABLE events(subject_id,event_id,event_type,source);
        """
            + MIGRATIONS[139]
        )
        for i in range(73):
            db.execute(
                "INSERT INTO thought_agenda_items VALUES('s',?,'goal',?,'open',?)", (i, i, i)
            )
            db.execute(
                "INSERT INTO thought_episodes VALUES('s',?,?,'reflect',?,NULL,?)",
                (i, str(i), question if i == 0 else "other", i),
            )
            db.execute(
                "INSERT INTO research_topics VALUES('s',?,'zzz','zzz','deferred',?,?)",
                (str(i), i, str(i)),
            )
            db.execute(
                "INSERT INTO research_topic_links VALUES('s',?,'thought','question_origin',?)",
                (str(i), str(i)),
            )
        for i in range(66):
            db.execute(
                "INSERT INTO events VALUES('s',?,'world_observation','safe_web_reader')", (str(i),)
            )
            db.execute(
                "INSERT INTO world_sources VALUES('s',?,?,'candidate')",
                (i, f"https://host{i}.example"),
            )
            db.execute(
                "INSERT INTO observations VALUES('s',?,?,?,NULL,?,?,NULL,'analyzed','[]',?)",
                (
                    i,
                    str(i),
                    str(i),
                    "AI GPU" if i < 2 else "noise",
                    now,
                    f"https://host{i}.example",
                ),
            )
        db.commit()
        assert follow_up(db, "s", now) is None
        assert not db.execute("SELECT * FROM research_discovery_cursor").fetchall()
        db.execute("BEGIN IMMEDIATE")
        follow_up(db, "s", now, advance=True)
        assert db.execute("SELECT parents FROM research_discovery_cursor").fetchone()[0] > 0
        db.rollback()
        assert not db.execute("SELECT * FROM research_discovery_cursor").fetchall()
        # Parked topics must rotate independently, not just benefit from the parent scan.
        pages = DiscoveryPages(db, "s")
        parked_seen = False
        for _ in range(20):
            pages.positions["parents"] = 0
            if ("0", question) in _seeds(db, "s", pages):
                parked_seen = True
                break
        assert parked_seen
    for turn in range(11):
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute(
                "INSERT INTO thought_agenda_items VALUES('s',?,'goal',?,'open',?)",
                (100 + turn, 100 + turn, 100 + turn),
            )
            item = follow_up(db, "s", now, advance=True)
            assert not db.execute(
                "SELECT * FROM research_discovery_cursor WHERE subject_id='other'"
            ).fetchall()
            if item:
                assert item["topic"] == question and item["origin_thought"] == "0"
                assert turn >= 8
                break
    else:
        pytest.fail("the original parent never saw the 65th and 66th readings")
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("UPDATE thought_agenda_items SET status='resolved' WHERE agenda_id=0")
        db.execute("UPDATE research_discovery_cursor SET parents=2,parked=2")
        assert follow_up(db, "s", now) is None


def _report_queue(
    db: Any, reports: ResearchReportStore, count: int, *, select: bool = True
) -> dict[str, dict[str, Any]]:
    """Real topics, queue, decision hashes and triggers; substitute only live evidence."""
    from noyra.cognition.topic_system import ensure_topic_connection

    topics = ResearchTopicStore(reports.database, reports.subject_id)
    stamp = "2026-01-01T00:00:00+00:00"
    settings = CognitionSettings(enabled=True)
    snapshots = {}
    for i in range(count):
        tid = ensure_topic_connection(
            db, reports.subject_id, f"How did measurement {i} change?", now=stamp
        ).topic_id
        topic = topics._get(db, tid)
        live = reports._live(db, topic, settings)
        live.pop("report_hash")
        live.update(status="requires_reassessment", invalidated_events=[str(i)])
        live["report_hash"] = content_hash(live)
        snapshots[tid] = live
        saved = reports._save(db, live, stamp)
        if select:
            request = db.execute(
                "SELECT request_id FROM research_report_reassessments WHERE report_id=?",
                (saved["report_id"],),
            ).fetchone()[0]
            with patch.object(reports, "_live", return_value=live):
                reports.decide(
                    db, request, settings, stamp, "select_for_research", "maintained interest"
                )
    return snapshots


def _changed(report: dict[str, Any], **changes: Any) -> dict[str, Any]:
    body = {**report, **changes}
    body.pop("report_hash")
    return {**body, "report_hash": content_hash(body)}


def test_reassessment_backfills_after_four_stale_heads() -> None:
    temp, kernel = case()
    try:
        store = ResearchReportStore(kernel.database, "topic-test")
        with kernel.database.transaction() as db:
            snapshots = _report_queue(db, store, 5)
        oldest = next(iter(snapshots))

        def live(db: Any, topic: Any, settings: Any) -> dict[str, Any]:
            saved = snapshots[topic["topic_id"]]
            return (
                saved
                if topic["topic_id"] == oldest
                else _changed(saved, invalidated_events=["different"])
            )

        with (
            kernel.database.read_transaction() as db,
            patch.object(store, "_live", side_effect=live),
        ):
            db.execute("PRAGMA query_only=ON")
            assert [i["topic_id"] for i in store.selected(db, CognitionSettings())] == [oldest]
    finally:
        kernel.close()
        temp.cleanup()


def test_selection_rotation_survives_empty_pages_restart_and_rollback() -> None:
    from noyra.core.database import Database
    from noyra.core.errors import ArchiveUnavailableError

    temp, kernel = case()
    settings = CognitionSettings(enabled=True)
    try:
        database = kernel.database
        reports = ResearchReportStore(database, "topic-test")
        with database.transaction() as db:
            snapshots = _report_queue(db, reports, 20)
        tids = list(snapshots)
        unavailable = set(tids[1:])

        def live(db: Any, topic: Any, settings: Any) -> dict[str, Any]:
            tid = topic["topic_id"]
            if tid in unavailable:
                raise ArchiveUnavailableError("unavailable")
            return _changed(snapshots[tid], search_history=[{"run": "new"}])

        with patch.object(ResearchReportStore, "_live", side_effect=live) as rebuild:
            with pytest.raises(RuntimeError, match="interrupt"), database.transaction() as db:
                page, positions = reports.selection_page(db, settings)
                assert not page and rebuild.call_count == 16
                reports.advance_selection(db, positions[-1])
                raise RuntimeError("interrupt")
            with database.transaction() as db:
                assert reports.selection_page(db, settings) == (page, positions)
                reports.advance_selection(db, positions[-1])
            reopened = Database(database.path)
            reports = ResearchReportStore(reopened, "topic-test")
            with reopened.read_transaction() as db:
                db.execute("PRAGMA query_only=ON")
                assert [row["topic_id"] for row in reports.selected(db, settings)] == tids[:1]
                assert not ResearchReportStore(reopened, "other").selected(db, settings)
            unavailable.clear()
            seen: list[str] = []
            for _ in range(5):
                with reopened.transaction() as db:
                    page, positions = reports.selection_page(db, settings)
                    assert len(page) == len(positions) == 4
                    seen.extend(row["topic_id"] for row in page)
                    reports.advance_selection(db, positions[-1])
            assert len(set(seen)) == len(seen) == 20
            with reopened.connection() as db:
                for table in ("goals", "actions", "model_calls", "research_report_deliveries"):
                    assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
                assert (
                    db.execute("SELECT count(*) FROM research_report_decisions").fetchone()[0] == 20
                )
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert not db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        kernel.close()
        temp.cleanup()


def test_database_report_restoration_is_new_but_context_edits_are_not() -> None:
    temp, kernel = case()
    try:
        reports = ResearchReportStore(kernel.database, "topic-test")
        stamp = "2026-01-02T00:00:00+00:00"
        with kernel.database.transaction() as db:
            snapshots = _report_queue(db, reports, 1)
            tid, original = next(iter(snapshots.items()))
            first = reports._head(db, tid)
            for field in (
                "history",
                "sources",
                "goals",
                "interest_context",
                "topic_revision",
                "follow_on_topics",
                "topic_status",
                "invalidated_events",
                "text",
            ):
                assert not reports._matches(original, _changed(original, **{field: "changed"}))
            covered = _changed(original, search_coverage={"older": False, "omitted": 0})
            assert reports._matches(original, covered) and reports._matches(covered, original)
            assert reports._save(db, covered, stamp)["report_id"] == first["report_id"]
            with pytest.raises(IntegrityError, match="hash mismatch"):
                reports._body({**covered, "search_coverage": {"older": True, "omitted": 1}})
            changed = reports._save(db, _changed(original, invalidated_events=["different"]), stamp)
            restored = reports._save(db, original, stamp)
            assert restored["report_id"] != first["report_id"]
            assert restored["supersedes_report_id"] == changed["report_id"]
            with pytest.raises(IntegrityError, match="restoration binding"):
                reports._read({**restored, "supersedes_report_id": first["report_id"]})
            assert reports._save(db, original, stamp) == restored
            assert (
                reports._save(db, _changed(original, search_history=[{"query": "new"}]), stamp)
                == restored
            )
            assert not reports.selected(db, CognitionSettings())
            with pytest.raises(IntegrityError, match="hash mismatch"):
                reports._read(
                    {
                        **restored,
                        "report_json": restored["report_json"].replace(
                            '"search_history":[]', '"search_history":[1]'
                        ),
                    }
                )
        assert len(reports.versions(tid)) == 3
        assert len(reports.diffs(tid)) == 2
        assert len(reports.pending_reassessments()) == 2
    finally:
        kernel.close()
        temp.cleanup()


def test_report_hold_is_topic_local_and_pending_work_recovers() -> None:
    from noyra.cognition.topic_evidence import PlanBindingError
    from noyra.core.database import Database
    from noyra.core.errors import ArchiveAuthenticationError

    temp, kernel = case()
    try:
        database = kernel.database
        reports = ResearchReportStore(database, "topic-test")
        settings = CognitionSettings(enabled=True)
        now = "2026-01-01T00:00:00+00:00"
        later = "2026-01-01T02:00:00+00:00"
        with database.transaction() as db:
            snapshots = _report_queue(db, reports, 3, select=False)
            topics = ResearchTopicStore(database, "topic-test")
            for tid in snapshots:
                topics._insert_link(db, tid, "hypothesis", tid, "compared")
            bad = db.execute(
                "SELECT topic_id FROM research_report_reassessments ORDER BY request_id LIMIT 1"
            ).fetchone()[0]

        def live(
            conn: Any, topic: Any, settings: Any, *, local_only: bool = True
        ) -> dict[str, Any]:
            assert local_only
            tid = topic["topic_id"]
            if tid == bad:
                reports._save(conn, _changed(snapshots[tid], invalidated_events=["partial"]), now)
                raise PlanBindingError("private query")
            return snapshots[tid]

        with patch.object(reports, "_live", side_effect=live):
            with pytest.raises(RuntimeError, match="interrupt"), database.transaction() as db:
                reports.review_due(db, settings, now)
                raise RuntimeError("interrupt")
            assert reports.maintenance_holds() == []
            with database.transaction() as db:
                reports.review_due(db, settings, now)
                reports.review_due(db, settings, now)
                assert (
                    db.execute("SELECT count(*) FROM research_report_decisions").fetchone()[0] == 2
                )
                assert (
                    db.execute("SELECT count(*) FROM research_report_versions").fetchone()[0] == 3
                )
                assert not db.execute("SELECT * FROM research_report_diffs").fetchall()
        reports = ResearchReportStore(Database(database.path), "topic-test")
        assert reports.maintenance_holds() == [
            dict(topic_id=bad, reason="plan_binding", attempts=1, failed_at=now, retry_at=later)
        ]
        assert not ResearchReportStore(database, "other").maintenance_holds()
        with patch.object(reports, "_live", side_effect=live), database.transaction() as db:
            for _ in range(3):
                reports.refresh_next(db, settings, now)
            reports.review_due(db, settings, now)
        assert reports.maintenance_holds()[0]["attempts"] == 1
        for error in (
            ArchiveAuthenticationError("bad archive"),
            IntegrityError("hash mismatch"),
            sqlite3.OperationalError("disk"),
        ):
            with (
                pytest.raises(type(error)),
                patch.object(reports, "_live", side_effect=error),
                database.transaction() as db,
            ):
                reports.refresh_next(db, settings, later)
        with (
            patch.object(
                reports,
                "_live",
                side_effect=lambda db, topic, settings, **kwargs: snapshots[topic["topic_id"]],
            ),
            database.transaction() as db,
        ):
            for _ in range(3):
                reports.refresh_next(db, settings, later)
            reports.review_due(db, settings, later)
            reports.review_due(db, settings, later)
            assert db.execute("SELECT count(*) FROM research_report_decisions").fetchone()[0] == 3
            assert db.execute("SELECT count(*) FROM research_report_versions").fetchone()[0] == 3
        assert reports.maintenance_holds() == []
    finally:
        kernel.close()
        temp.cleanup()


def test_history_keyset_survives_ties_moved_anchor_and_independent_detail_pages() -> None:
    from noyra.cognition.research_history import _ref
    from noyra.cognition.topic_system import ensure_topic_connection

    temp, kernel = case()
    try:
        database = kernel.database
        subject = "topic-test"
        now = "2026-10-01T00:00:00+00:00"
        with database.transaction() as db:
            ids = sorted(
                ensure_topic_connection(db, subject, f"Question {n}?", now=now).topic_id
                for n in range(50)
            )
        first = research_history(database, subject)
        assert len(first["items"]) == 24 and first["truncated"]
        assert not any(tid in str(first) for tid in ids)
        topics = ResearchTopicStore(database, subject, clock=lambda: "2026-11-01T00:00:00+00:00")
        topics.withdraw(ids[23], "updated after reading")
        second = research_history(database, subject, cursor=first["next_cursor"])
        third = research_history(database, subject, cursor=second["next_cursor"])
        with patch("noyra.cognition.research_history._ref", wraps=_ref) as refs:
            selected = research_history(
                database, subject, _ref(subject, ids[-1]), cursor=second["next_cursor"]
            )
            assert selected["items"] == third["items"]
            assert selected["detail"]["question"] == third["items"][-1]["question"]
            assert refs.call_count < 2 * len(ids)
        assert third["next_cursor"] is None and len(third["items"]) == 2
        assert [i["ref"] for page in (first, second, third) for i in page["items"]] == [
            _ref(subject, k) for k in ids
        ]
        assert (
            research_history(database, subject, _ref(subject, ids[23]))["detail"]["timeline"][0][
                "state"
            ]
            == "withdrawn"
        )
        with pytest.raises(NotFoundError):
            research_history(database, "other", cursor=first["next_cursor"])
        with (
            patch("noyra.cognition.research_history._ref", return_value="a" * 16),
            pytest.raises(NotFoundError),
        ):
            research_history(database, subject, "a" * 16)
        tid = ids[-1]
        ref = _ref(subject, tid)
        assert (
            research_history(database, subject, ref)["detail"]["question"]
            == third["items"][-1]["question"]
        )
        reports = ResearchReportStore(database, subject)
        with database.transaction() as db:
            for i in range(34):
                topics._save(db, dict(topics._get(db, tid)), f"revision {i}")
                if i >= 24:
                    reports._save(
                        db, reports._live(db, topics._get(db, tid), CognitionSettings()), now
                    )
        detail = research_history(database, subject, ref)["detail"]
        assert len(detail["timeline"]) == 32 and len(detail["reports"]) == 8
        older = research_history(
            database,
            subject,
            ref,
            before_revision=detail["next_revision"],
            before_report=detail["next_report"],
        )["detail"]
        assert [v["revision"] for v in older["timeline"]] == [3, 2, 1]
        assert [v["revision"] for v in older["reports"]] == [27, 26]
        assert older["next_revision"] is older["next_report"] is None
        with pytest.raises(NotFoundError):
            research_history(
                database, subject, _ref(subject, ids[0]), before_report=detail["next_report"]
            )
        with pytest.raises(NotFoundError):
            research_history(database, subject, ref, before_revision=36)
    finally:
        kernel.close()
        temp.cleanup()


def test_old_topic_inventory_never_consumes_creation_window_or_invents_zero() -> None:
    from noyra.cognition.topic_system import ensure_topic_connection

    temp, kernel = case()
    try:
        now = datetime(2026, 12, 1, tzinfo=UTC)
        with kernel.database.transaction() as db:
            for i in range(512):
                ensure_topic_connection(db, "topic-test", f"Old {i}", now="2025-11-01T00:00:00Z")
            before = growth_snapshot(db, "topic-test", now, float("inf"))
            assert before["portfolio"]["gathering"] == 512
            ensure_topic_connection(db, "topic-test", "Old 513", now="2025-11-01T00:00:00Z")
            old = growth_snapshot(db, "topic-test", now, float("inf"))
            assert old["topics"]["new"] == [0, 0] and old["inventory"]["retained"] == 513
            assert old["portfolio"] == {"status": "limited"}
            ensure_topic_connection(db, "topic-test", "Fresh", now="2026-11-01T00:00:00Z")
            data = growth_snapshot(db, "topic-test", now, float("inf"))
            assert data["topics"]["new"] == [0, 1] and len(data["topics"]["recent"]) == 5
            assert data["inventory"]["recorded_states"]["gathering"] == 514
            assert "Old" not in str(data) and "Fresh" not in str(data)
    finally:
        kernel.close()
        temp.cleanup()


def test_monthly_strata_keep_rare_calls_and_distinguish_unknown_and_retries() -> None:
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE model_calls(call_id,subject_id,purpose,status,error_code,created_at);
            CREATE TABLE model_attempts(call_id,subject_id,attempt_number,reserved_input_tokens,
                status,input_tokens,output_tokens,cost_microusd,usage_source,reserved_output_tokens,
                reserved_cost_microusd);
            CREATE TABLE events(subject_id,payload_json,payload_hash,event_type,source,
                payload_archive_key);
            INSERT INTO model_calls VALUES
            ('sleep','s','sleep_reflection:private','unknown',NULL,'2026-11-01T00:00:00Z'),
            ('early','s','sleep_reflection:a','succeeded',NULL,'2026-10-31T23:59:59Z'),
            ('late','s','sleep_reflection:b','succeeded',NULL,'2026-12-01T00:00:00Z'),
            ('bad','other','sleep_reflection:c','succeeded',NULL,'2026-11-01T00:00:00Z'),
            ('pending','s','expression_plan:secret','prepared',NULL,'2026-11-01T00:00:00Z');
            INSERT INTO model_attempts VALUES
            ('sleep','s',1,4097,'unknown',0,0,0,'provider',0,0),
            ('sleep','s',2,20,'unknown',0,0,0,'provider',0,0),
            ('pending','s',1,4096,'authorized',0,0,0,'provider',0,0);
        """)
        db.executemany(
            "INSERT INTO model_calls VALUES (?,'s','world_cognition:private','failed',"
            "'structured_output_invalid','2026-11-02T00:00:00Z')",
            [(i,) for i in range(100)],
        )
        db.execute("PRAGMA query_only=ON")
        end = datetime(2026, 12, 1, tzinfo=UTC)
        data = growth_snapshot(db, "s", end + timedelta(microseconds=800), float("inf"))
        assert data["as_of"] == data["monthly"]["end"] == end.isoformat()
        assert set(data["pipeline"]["families"]) == {"world"}
        families = data["monthly"]["families"]
        assert set(families["sleep"]) == {"large"}
        sleep = families["sleep"]["large"]
        assert (
            sleep["calls"] == sleep["unknown"] == 1
            and sleep["known"] == 0
            and sleep["small_sample"]
        )
        assert families["expression"]["standard"]["pending"] == 1
        world = families["world"]["unspecified"]
        assert world["known"] == world["invalid_structure"] == 100 and not world["small_sample"]
        assert "private" not in str(data) and "secret" not in str(data)


def test_growth_expensive_sql_has_an_independent_deadline() -> None:
    from noyra.cognition.growth import GrowthWindow

    temp, kernel = case()
    try:

        def expensive(window: GrowthWindow) -> dict[str, Any]:
            window.db.execute("""WITH RECURSIVE cnt(i) AS (VALUES(1) UNION ALL
                SELECT i+1 FROM cnt WHERE i<100000000) SELECT sum(i) FROM cnt""").fetchone()
            raise AssertionError("SQL was not interrupted")

        expensive.__name__ = "topics"
        with (
            kernel.database.read_transaction() as db,
            patch.object(GrowthWindow, "topics", expensive),
        ):
            db.execute("PRAGMA query_only=ON")
            start = time.monotonic()
            data = growth_snapshot(
                db, "topic-test", datetime.now(UTC), start + 1, manage_progress=True
            )
            assert data["limits"]["topics"] == "timeout"
            assert data["topics"] == {"status": "unavailable"}
            assert data["efficiency"]["status"] == data["pipeline"]["status"] == "ok"
            assert db.total_changes == 0 and db.in_transaction
            # An expired growth slice must not interrupt a later consumer.
            growth_snapshot(db, "topic-test", datetime.now(UTC), 0, manage_progress=True)
            assert (
                db.execute("""WITH RECURSIVE cnt(i) AS (VALUES(1) UNION ALL
                SELECT i+1 FROM cnt WHERE i<1000) SELECT max(i) FROM cnt""").fetchone()[0]
                == 1000
            )
    finally:
        kernel.close()
        temp.cleanup()


@pytest.mark.parametrize(
    "count,oversized", [(7, False), (8, False), (9, False), (8, True), (9, True)]
)
def test_plan_coverage_precedes_byte_limits_and_never_backfills(
    count: int, oversized: bool
) -> None:
    from contextlib import closing

    from noyra.cognition.research import AutonomousResearch
    from noyra.cognition.topic_evidence import _plan_window

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE research_search_runs(subject_id,goal_id,project_id,phase_id,
            rounds_json,plan_json,accepted_source_ids_json,query_hash,status,research_id);
            CREATE TABLE metacognitive_outcomes(subject_id,strategy,source_type,
                source_id,decision_id);""")
        for i in range(count):
            db.execute(
                "INSERT INTO research_search_runs VALUES "
                "('s','g',NULL,NULL,?,?, '[]',?,'accepted',?)",
                (
                    "x" * 262145 if oversized and i == count - 1 else "[]",
                    json.dumps({"goal_id": "g", "query": "q"}),
                    content_hash("q"),
                    str(i),
                ),
            )
        with patch.object(AutonomousResearch, "verified_readings", return_value=[]) as verify:
            plans, coverage = _plan_window(db, "s", "g")
        assert coverage == dict(older=count > 8, omitted=int(oversized))
        assert len(plans) == verify.call_count == min(8, count) - int(oversized)
        if count > 8:
            assert "0" not in [p["run"] for p in plans]
        report = dict(search_history=plans, goals=["g"], sources={}, history=[])
        usage = _cost(db, "s", dict(report, search_coverage=coverage))
        assert ("older_plans" in usage["issues"]) == (count > 8)
        assert ("oversize" in usage["issues"]) == oversized
        assert "unmapped" in usage["issues"] and usage["total_microusd"] is None
        assert "legacy_window" in _cost(db, "s", report)["issues"]


def test_complete_eight_plan_window_is_not_a_lifetime_bill() -> None:
    from contextlib import closing

    from noyra.cognition.work_usage import CognitiveWorkUsageProjection

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE metacognitive_outcomes(subject_id,strategy,source_type,
                source_id,decision_id);
            CREATE TABLE model_calls(call_id,subject_id,status,usage_estimated);
            CREATE TABLE model_attempts(call_id,subject_id,status,usage_source,
                pricing_snapshot_json,cost_microusd);
            INSERT INTO model_calls VALUES ('shared','s','succeeded',0);
            INSERT INTO model_attempts VALUES ('shared','s','succeeded','provider',
                '{"status":"priced"}',9);
        """)
        db.executemany(
            "INSERT INTO metacognitive_outcomes VALUES ('s','research','research_run',?,?)",
            [(i, i) for i in range(8)],
        )
        report = dict(
            search_history=[dict(run=i) for i in range(8)],
            goals=["g"],
            sources={},
            history=[],
            search_coverage=dict(older=False, omitted=0),
        )

        def linked(i: int) -> dict[str, Any]:
            return dict(
                research_id=i,
                actual_goal_id="g",
                cost_complete=True,
                calls=[dict(call_id="shared")],
            )

        with patch.object(CognitiveWorkUsageProjection, "for_decision", side_effect=linked):
            full = _cost(db, "s", report)
            assert full["total_microusd"] == 9 and full["calls"] == 1 and not full["issues"]
            assert full["lifetime_microusd"] is None and full["scope"] == "version_shared_inputs"
            for state, issue in (("unknown", "unsettled"), ("succeeded", "unpriced")):
                db.execute(
                    "UPDATE model_attempts SET status=?, pricing_snapshot_json=NULL", (state,)
                )
                partial = _cost(db, "s", report)
                assert partial["issues"] == [issue] and partial["total_microusd"] is None
            with pytest.raises(IntegrityError, match="coverage"):
                _cost(db, "s", dict(report, search_coverage=dict(older=False, omitted=1)))


def test_report_verification_cap_keeps_raw_volume_separate_from_results() -> None:
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE research_report_versions(subject_id,topic_id,report_id,report_hash,
                topic_revision,status,report_json,created_at);
            CREATE TABLE research_report_deliveries(subject_id,topic_id,report_id,acceptance_json,
                acceptance_hash,criteria_hash,created_at);
            CREATE TABLE model_calls(subject_id,call_id,purpose,created_at);
            CREATE TABLE model_attempts(subject_id,call_id);
            INSERT INTO model_calls VALUES ('s','call','world_cognition:q','2026-11-05');
            INSERT INTO model_attempts VALUES ('s','call'), ('s','call');
        """)
        end = datetime(2026, 12, 1, tzinfo=UTC)
        stamp = "2026-11-05T01:02:03Z"
        for i in range(66):
            report = dict(
                format="noyra-research-report/v1",
                topic_id="t",
                topic_revision=i,
                status="reviewed",
                history=[dict(call_id="shared", reviewed_at=stamp)],
            )
            report["report_hash"] = content_hash(report)
            db.execute(
                "INSERT INTO research_report_versions VALUES ('s','t',?,?,?,'reviewed',?,?)",
                (
                    i,
                    report["report_hash"],
                    i,
                    json.dumps(report),
                    end.isoformat() if i == 0 else stamp,
                ),
            )
            if i < 64:
                continue
            data = growth_snapshot(db, "s", end, float("inf"))
            assert data["volume"] == dict(
                status="ok", world_calls=1, attempts=2, versions=i, report_rows=i
            )
            if i == 64:
                assert data["results"] == dict(status="ok", comparisons=[0, 1], deliveries=[0, 0])
            else:
                assert data["results"] == {"status": "limited"}
                assert data["limits"]["results"] == "row_or_payload_cap"


def test_reading_cap_never_exposes_a_truncated_host_distribution() -> None:
    from contextlib import closing

    from noyra.world.store import ObservationStore

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE observations(subject_id,source_id,event_id,canonical_url,title,
                content_hash,media_type,http_etag,http_last_modified,fetched_at,record_hash,status,
                injection_signals_json);
            CREATE TABLE events(subject_id,event_id,source,event_type);
        """)
        end = datetime(2026, 12, 1, tzinfo=UTC)
        for i in range(2050):
            row = dict(
                source_id="source",
                event_id=str(i),
                canonical_url="https://example.org/test",
                title="private title",
                content_hash="same",
                media_type="text/html",
                http_etag=None,
                http_last_modified=None,
                fetched_at=end.isoformat() if i == 0 else "2026-11-10T00:00:00Z",
            )
            db.execute(
                "INSERT INTO events VALUES ('s',?,'safe_web_reader','world_observation')", (str(i),)
            )
            db.execute(
                "INSERT INTO observations VALUES ('s',?,?,?,?,?,?,?,?,?,?,'analyzed','[]')",
                (*row.values(), ObservationStore._row_hash(row, ())),
            )
            if i < 2048:
                continue
            data = growth_snapshot(db, "s", end, float("inf"))
            if i == 2048:
                assert data["reading"]["reads"] == data["reading"]["largest"] == [0, 2048]
                assert data["reading"]["distinct"] == [0, 1]
                assert "private title" not in str(data)
            else:
                assert data["reading"] == {"status": "limited"}
