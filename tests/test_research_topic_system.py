from __future__ import annotations

import sqlite3
import tempfile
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


@pytest.mark.parametrize("version", [131, 132, 135, 137, 138, 139])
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
                                  fetched_at,content_archive_key,status,injection_signals_json);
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
                "INSERT INTO observations VALUES('s',?,?,?,NULL,?,?,NULL,'analyzed','[]')",
                (i, str(i), str(i), "AI GPU" if i < 2 else "noise", now),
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
