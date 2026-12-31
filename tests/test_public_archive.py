from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from noyra.core import SubjectKernel
from noyra.core.database import CURRENT_SCHEMA_VERSION
from noyra.core.errors import IntegrityError, NotFoundError
from noyra.core.event_archive import EventPayloadArchive
from noyra.core.events import EventStore
from noyra.core.types import content_hash, new_id
from noyra.interaction.public_archive import PUBLIC_KINDS, PublicArchive, PublicationConflict


@pytest.fixture
def archive(tmp_path: Path) -> Iterator[tuple[PublicArchive, SubjectKernel]]:
    kernel = SubjectKernel(tmp_path / "data.sqlite3", "archive-test", content_hash("archive-test"))
    kernel.boot()
    kernel.orient()
    kernel.activate()
    yield PublicArchive(kernel.database), kernel
    kernel.close()


def publication(**changes: Any) -> dict[str, Any]:
    return {
        "publication_id": "public-example-01",
        "kind": "goal",
        "title": "公开目标",
        "summary": "仅公开审核摘要",
        "body": "公开说明",
        "details": {"status": "active"},
        "expected_revision": 0,
        "confirm_public": True,
        **changes,
    }


@pytest.mark.parametrize("kind", ["goal", "project", "prediction", "research", "sleep", "update"])
def test_explicit_publication_and_no_private_auto_copy(
    archive: tuple[PublicArchive, SubjectKernel], kind: str
) -> None:
    store, kernel = archive
    assert store.admin(kernel.subject_id) == []
    item = store.publish(kernel.subject_id, publication(kind=kind), actor="web-operator")
    assert item["provenance"] == "operator_summary"
    assert item["revision"] == 1
    assert set(item) == {
        "id",
        "kind",
        "title",
        "summary",
        "body",
        "status",
        "details",
        "revision",
        "occurred_at",
        "updated_at",
        "provenance",
    }


def test_retry_revision_conflict_and_withdrawal(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    first = store.publish(kernel.subject_id, publication(), actor="operator")
    assert store.publish(kernel.subject_id, publication(), actor="operator") == first
    with pytest.raises(PublicationConflict):
        store.publish(kernel.subject_id, publication(title="changed"), actor="operator")
    updated = store.publish(
        kernel.subject_id, publication(title="changed", expected_revision=1), actor="operator"
    )
    assert updated["occurred_at"] == first["occurred_at"]
    assert updated["revision"] == 2
    with pytest.raises(PublicationConflict):
        store.withdraw(kernel.subject_id, first["id"], 1, actor="operator")
    store.withdraw(kernel.subject_id, first["id"], 2, actor="operator")
    assert store.admin(kernel.subject_id)[0]["status"] == "withdrawn"
    with kernel.database.connection() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM public_publication_revisions").fetchone()[0]
            == 3
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"confirm_public": False},
        {"expected_revision": True},
        {"private_reason": "secret"},
        {"details": {"token": "secret"}},
        {"title": "\ud800"},
        {"kind": "prediction", "details": {"probability": float("nan")}},
        {"kind": "prediction", "details": {"probability": True}},
        {
            "kind": "research",
            "details": {"sources": [{"title": "secret", "url": "https://user:pass@example.com"}]},
        },
    ],
)
def test_rejects_unapproved_or_malformed_fields(
    archive: tuple[PublicArchive, SubjectKernel], changes: dict[str, Any]
) -> None:
    store, kernel = archive
    with pytest.raises((ValueError, UnicodeError)):
        store.publish(kernel.subject_id, publication(**changes), actor="operator")
    assert store.admin(kernel.subject_id) == []


def test_source_subject_and_record_isolation(archive: tuple[PublicArchive, SubjectKernel]) -> None:
    store, kernel = archive
    with pytest.raises(NotFoundError):
        store.publish(kernel.subject_id, publication(source_id="unowned-goal"), actor="operator")
    item = store.publish(kernel.subject_id, publication(), actor="operator")
    assert store.admin("another-subject") == []
    with pytest.raises(NotFoundError):
        store.withdraw("another-subject", item["id"], 1, actor="operator")
    with pytest.raises(NotFoundError):
        store.publish("another-subject", publication(), actor="operator")


def test_public_schema_has_fixed_reviewed_fingerprints(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    from noyra.core.runtime_export import RuntimeLogExporter

    _, kernel = archive
    # Reviewed whole-database schema 141, including non-archive tables. Versions
    # 108-112 add acquisition state, its immutable-cache guard, an agenda
    # revision index, append-only thought-round closures and bounded scheduling state.
    # v113 adds explicit email identity versions and per-event mailbox evidence.
    # v114 adds bounded lookup indexes; v115-v116 add immutable workflow
    # export acceptance and increment-parent metadata. v117 replaces workflow
    # publication guards; v118 adds publisher-scoped knowledge trust and v119
    # adds a bounded runtime-observation index. v120 guards reflection erasure;
    # v121 gates memory-integration reason redaction on privacy receipts.
    # v122-v123 record memory-block revision lineage. v124-v125 add
    # receipt-bound redaction for memory blocks and entity graphs.
    # v133 adds topic edges; v134 binds evidence to claim revisions. v135-v138 add
    # report history, reassessment decisions, cursor, diffs, deliveries and follow-ups.
    # v140 adds report maintenance holds and a governance selection position.
    # v139 adds subject-local discovery positions without changing existing records.
    # v141 indexes report windows and private history pages without rewriting data.
    # Keep independent literals for the whole database fingerprints,
    # never derive the expectation from the implementation's fingerprint registry.
    with kernel.database.connection() as connection:
        assert (
            connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()[0]
            == str(CURRENT_SCHEMA_VERSION)
            == "141"
        )
        assert (
            kernel.database.schema_ddl_fingerprint(connection)
            == "b67a035c784800c1f5d74a93eac43d43dad4d10460d836d7949ac71d1d1ee3cd"
        )
        assert (
            kernel.database.schema_structure_fingerprint(connection)
            == "fb7d005a4fe5cdce959634885cc0551b9139b740305d03d155b18583eea56c0a"
        )
        # Run the exporter's real table, subject and parent-edge checks in
        # the fast schema preflight, before snapshot/publication tests run.
        tables = RuntimeLogExporter._tables(connection)
        graph = RuntimeLogExporter._ownership_graph(connection, CURRENT_SCHEMA_VERSION, tables)
        assert set(graph) == set(tables)


@pytest.mark.parametrize("old_version", [107, 108, 109, 110, 133, 138, 139, 140])
def test_schema_upgrade_preserves_reviewed_public_archive(
    tmp_path: Path,
    old_version: int,
) -> None:
    database_path = tmp_path / "archive-upgrade.sqlite3"
    subject_id = "archive-upgrade-test"
    genesis = content_hash("archive-upgrade-test")
    with patch("noyra.core.database.CURRENT_SCHEMA_VERSION", old_version):
        old = SubjectKernel(database_path, subject_id, genesis)
        try:
            old.boot()
            old.orient()
            old.activate()
            archive = PublicArchive(old.database)
            published = archive.publish(subject_id, publication(), actor="web-operator")
            withdrawn = archive.publish(
                subject_id,
                publication(publication_id="withdrawn-before-upgrade"),
                actor="web-operator",
            )
            archive.withdraw(subject_id, withdrawn["id"], 1, actor="web-operator")
            expected_admin = archive.admin(subject_id)
            expected = archive.page(subject_id, kind="goal", identifier=published["id"])["items"]
            with old.database.connection() as connection:
                assert connection.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()[0] == str(old_version)
            with old.database.connection() as connection:
                archive_schema = connection.execute(
                    "SELECT type,name,sql FROM sqlite_master "
                    "WHERE name GLOB 'public_*' ORDER BY type,name"
                ).fetchall()
                assert archive_schema
                expected_schema = [tuple(row) for row in archive_schema]
        finally:
            old.close()
    current = SubjectKernel(database_path, subject_id, genesis)
    try:
        current.database.assert_schema_contract()
        archive = PublicArchive(current.database)
        assert archive.admin(subject_id) == expected_admin
        assert archive.page(subject_id, kind="goal", identifier=withdrawn["id"])["items"] == []
        assert (
            archive.page(subject_id, kind="goal", identifier=published["id"])["items"] == expected
        )
        with current.database.connection() as connection:
            actual_schema = connection.execute(
                "SELECT type,name,sql FROM sqlite_master "
                "WHERE name GLOB 'public_*' ORDER BY type,name"
            ).fetchall()
            assert [tuple(row) for row in actual_schema] == expected_schema
            assert connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()[0] == str(CURRENT_SCHEMA_VERSION)
    finally:
        current.close()


def test_publication_kind_is_bound_as_data_not_interpolated_into_sql(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    for kind in sorted(PUBLIC_KINDS):
        spec = store._spec(kind)
        assert spec[2] == "status='published' AND kind=?"
        assert spec[7] == (kind,)

    with pytest.raises(ValueError, match="invalid public category"):
        store._spec("goal'legacy")
    with pytest.raises(ValueError, match="invalid public category"):
        store.page(kernel.subject_id, kind="goal'legacy")


def test_page_filters_keyset_and_withdrawal(archive: tuple[PublicArchive, SubjectKernel]) -> None:
    store, kernel = archive
    for index in range(6):
        store.publish(
            kernel.subject_id,
            publication(publication_id=f"publication-{index}", title=f"公开标题{index}"),
            actor="operator",
        )
    first = store.page(kernel.subject_id, kind="goal", limit=2)
    second = store.page(kernel.subject_id, kind="goal", limit=2, cursor=first["next_cursor"])
    assert len(first["items"]) == len(second["items"]) == 2
    assert not {r["id"] for r in first["items"]} & {r["id"] for r in second["items"]}
    with pytest.raises(ValueError):
        store.page("another-subject", kind="goal", cursor=first["next_cursor"])
    with pytest.raises(ValueError):
        store.page(kernel.subject_id, kind="project", cursor=first["next_cursor"])
    assert len(store.page(kernel.subject_id, kind="goal", search="标题1")["items"]) == 1
    record = first["items"][0]
    store.withdraw(kernel.subject_id, record["id"], 1, actor="operator")
    assert store.page(kernel.subject_id, kind="goal", identifier=record["id"])["items"] == []
    assert len(store.page(kernel.subject_id)["items"]) >= 5


def test_lifecycle_projects_only_state_and_not_reason(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    kernel.lifecycle.transition("paused", "PRIVATE-SENTINEL", actor="operator")
    page = store.page(kernel.subject_id, kind="lifecycle")
    # A millisecond can contain several transitions; the public timeline uses
    # event IDs to break ties, while overview carries the current state.
    paused = store.page(kernel.subject_id, kind="lifecycle", status="paused")
    assert len(paused["items"]) == 1
    assert paused["items"][0]["details"] == {"from": "active", "to": "paused"}
    assert all(set(item["details"]) == {"from", "to"} for item in page["items"])
    assert "PRIVATE-SENTINEL" not in str(page)
    assert "PRIVATE-SENTINEL" not in str(paused)
    overview = store.overview(kernel.subject_id)
    assert set(overview["lifecycle"]) == {"state", "changed_at"}
    assert overview["lifecycle"]["state"] == "paused"
    assert "PRIVATE-SENTINEL" not in str(overview)


@pytest.mark.parametrize("reverse_ids", [False, True])
def test_tied_lifecycle_timeline_paginates_without_confusing_current_state(
    tmp_path: Path, reverse_ids: bool
) -> None:
    numbers = iter(range(10000, 0, -1) if reverse_ids else range(10000))

    def controlled_id(prefix: str) -> str:
        return f"evt_{next(numbers):032x}" if prefix == "evt" else new_id(prefix)

    with (
        patch("noyra.core.lifecycle.utc_now", return_value="2026-01-01T00:00:00.000+00:00"),
        patch("noyra.core.events.new_id", side_effect=controlled_id),
    ):
        kernel = SubjectKernel(tmp_path / "tied.sqlite3", "lifecycle-tied", content_hash("tied"))
        try:
            kernel.boot()
            kernel.orient()
            kernel.activate()
            kernel.lifecycle.transition("paused", "PRIVATE-SENTINEL", actor="operator")
            store = PublicArchive(kernel.database)
            with kernel.database.connection() as connection:
                events = connection.execute(
                    "SELECT event_id,occurred_at,payload_json FROM events WHERE subject_id=? "
                    "AND event_type='lifecycle_transition' AND privacy_level='public_status'",
                    (kernel.subject_id,),
                ).fetchall()
            assert len(events) >= 3
            assert len({event["occurred_at"] for event in events}) == 1
            expected_ids = sorted((event["event_id"] for event in events), reverse=True)
            expected_details = {
                event["event_id"]: {
                    key: json.loads(event["payload_json"])[key] for key in ("from", "to")
                }
                for event in events
            }
            collected = []
            cursor = None
            seen_cursors: set[str] = set()
            while True:
                page = store.page(kernel.subject_id, kind="lifecycle", limit=2, cursor=cursor)
                assert "PRIVATE-SENTINEL" not in str(page)
                collected.extend(page["items"])
                assert len(collected) <= len(events)
                cursor = page["next_cursor"]
                if cursor is None:
                    break
                assert cursor not in seen_cursors
                seen_cursors.add(cursor)
            assert [item["id"] for item in collected] == expected_ids
            assert {item["id"]: item["details"] for item in collected} == expected_details
            overview = store.overview(kernel.subject_id)
            assert overview["lifecycle"]["state"] == "paused"
            assert "PRIVATE-SENTINEL" not in str(overview)
            EventStore(kernel.database).verify_chain(kernel.subject_id)
        finally:
            kernel.close()


def test_management_cursor_keeps_withdrawn_rows_and_subject_isolation(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    for index in range(5):
        store.publish(
            kernel.subject_id, publication(publication_id=f"manage-{index:04}"), actor="operator"
        )
    store.withdraw(kernel.subject_id, "manage-0002", 1, actor="operator")
    first = store.admin_page(kernel.subject_id, limit=2)
    second = store.admin_page(kernel.subject_id, limit=2, cursor=first["next_cursor"])
    assert len(first["items"]) == len(second["items"]) == 2
    assert any(row["status"] == "withdrawn" for row in first["items"])
    assert not {r["id"] for r in first["items"]} & {r["id"] for r in second["items"]}
    with pytest.raises(ValueError):
        store.admin_page("another-subject", cursor=first["next_cursor"])
    with pytest.raises(ValueError):
        store.admin_page(kernel.subject_id, cursor="bad!")


def test_archive_lists_use_excerpts_and_detail_fetches_full_public_body(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    item = store.publish(kernel.subject_id, publication(body="公开正文" * 4000), actor="operator")
    assert store.page(kernel.subject_id, kind="goal")["items"][0]["body"] == ""
    assert (
        store.page(kernel.subject_id, kind="goal", identifier=item["id"])["items"][0]["body"]
        == "公开正文" * 4000
    )
    with pytest.raises(ValueError):
        store.page(kernel.subject_id, identifier="")


def test_optional_summary_status_uses_the_displayed_default_for_filtering(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    default = store.publish(
        kernel.subject_id, publication(kind="update", details={}), actor="operator"
    )
    active = store.publish(
        kernel.subject_id,
        publication(publication_id="active-update", kind="update"),
        actor="operator",
    )
    assert [
        row["id"]
        for row in store.page(kernel.subject_id, kind="update", status="published")["items"]
    ] == [default["id"]]
    assert [
        row["id"] for row in store.page(kernel.subject_id, kind="update", status="active")["items"]
    ] == [active["id"]]


def test_status_filter_and_management_identity_preserve_legacy_legal_values(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    item = store.publish(
        kernel.subject_id, publication(details={"status": "Custom Status 1"}), actor="operator"
    )
    assert (
        store.page(kernel.subject_id, kind="goal", status="Custom Status 1")["items"][0]["id"]
        == item["id"]
    )
    exact = store.admin_item(kernel.subject_id, item["id"])
    assert exact is not None
    assert exact["revision"] == 1
    assert store.admin_item("other-subject", item["id"]) is None


def test_existing_public_records_keep_private_sources_out_of_v2(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    from noyra.interaction import (
        InteractionStore,
        PublicDiaryStore,
        PublicPostInput,
        PublicPostStore,
    )
    from noyra.sleep import SleepEngine, SleepReflectionPlan

    store, kernel = archive
    subject = kernel.subject_id
    messages = InteractionStore(kernel.database)
    public = messages.send(subject, "public:local", "PRIVATE-COUNTERPARTY", "Public outgoing")
    messages.send(subject, "local", "PRIVATE-COUNTERPARTY", "PRIVATE-OUTGOING")
    messages.receive(subject, "public:local", "PRIVATE-COUNTERPARTY", "PRIVATE-INCOMING")
    action = kernel.action_ledger.prepare(
        subject, "observe", "local-test", "PRIVATE-TARGET", {"input": "PRIVATE-INPUT"}
    )
    kernel.action_ledger.start(action.action_id)
    kernel.action_ledger.finish(
        action.action_id,
        "succeeded",
        {"output": "PRIVATE-RESULT"},
        public_explanation="Public activity",
    )
    posts = PublicPostStore(kernel.database)
    approved = posts.create(
        subject,
        PublicPostInput(kind="post", title="Approved", content="Public post"),
        author_provenance="operator",
    )
    posts.create(
        subject,
        PublicPostInput(kind="post", title="PRIVATE-PENDING", content="PRIVATE-POST"),
        author_provenance="operator",
    )
    posts.moderate(
        approved.post_id,
        subject_id=subject,
        status="published",
        actor="operator",
        reason="PRIVATE-MODERATION",
    )
    sleep = SleepEngine(kernel.database, subject)
    run = sleep.start("subject_choice", "PRIVATE-SLEEP-REASON")
    sleep.begin_reflection(run.sleep_id)
    diary_body = "公开日记" * 4_000
    sleep.commit_reflection(
        run.sleep_id,
        SleepReflectionPlan(
            summary="PRIVATE-REFLECTION",
            public_diary_candidate=diary_body,
        ),
    )
    sleep.enter_deep_sleep(run.sleep_id)
    sleep.wake(run.sleep_id, "PRIVATE-WAKE", force=True)
    sleep.complete_wake(run.sleep_id)
    diary = PublicDiaryStore(kernel.database).publish(
        subject, run.sleep_id, "Public diary", diary_body
    )
    timeline = store.page(subject, limit=100)
    assert "PRIVATE-" not in str(timeline)
    assert "PRIVATE-" not in str(store.overview(subject))
    assert {"diary", "behavior", "interaction", "post", "lifecycle"} <= {
        item["kind"] for item in timeline["items"]
    }
    assert all(item["body"] == "" for item in timeline["items"])
    assert (
        store.page(subject, kind="diary", identifier=diary.entry_id)["items"][0]["body"]
        == diary_body
    )
    assert store.page(subject, kind="interaction")["items"][0]["id"] == public.interaction_id
    assert store.page(subject, kind="post")["items"][0]["id"] == approved.post_id


def test_public_interactions_verify_hashes_and_case_sensitive_namespace(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    from noyra.interaction import InteractionStore

    store, kernel = archive
    messages = InteractionStore(kernel.database)
    upper = messages.send(kernel.subject_id, "PUBLIC:local", "peer", "must stay private")
    lower = messages.send(kernel.subject_id, "public:local", "peer", "approved")
    assert [item["id"] for item in store.page(kernel.subject_id, kind="interaction")["items"]] == [
        lower.interaction_id
    ]
    with kernel.database.transaction() as connection:
        connection.execute(
            "UPDATE interactions SET content=? WHERE interaction_id=?",
            ("tampered", lower.interaction_id),
        )
    with pytest.raises(IntegrityError):
        store.page(kernel.subject_id, kind="interaction")
    assert upper.interaction_id != lower.interaction_id


@pytest.mark.parametrize("legacy_layout", [False, True])
def test_public_lifecycle_remains_readable_after_verified_cold_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_layout: bool
) -> None:
    from noyra.interaction import public_archive as module

    assert module.MAX_PUBLIC_QUERY_SECONDS == 2.0
    # This tests cold-archive contents, not subprocess startup speed under
    # coverage. The real deadline/termination contract is tested separately
    # in test_public_cold_reader with an intentionally blocked IPC worker.
    monkeypatch.setattr(module, "MAX_PUBLIC_QUERY_SECONDS", 10.0)
    kernel = SubjectKernel(
        tmp_path / "archive.sqlite3", "lifecycle-archive", content_hash("lifecycle")
    )
    kernel.boot()
    kernel.orient()
    kernel.activate()
    try:
        event = EventStore(kernel.database).append(
            kernel.subject_id,
            "lifecycle_transition",
            "test",
            {"from": "active", "to": "paused"},
            privacy_level="public_status",
            occurred_at="2020-01-01T00:00:00+00:00",
        )
        monkeypatch.setenv(
            "NOYRA_ARCHIVE_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"A" * 32).decode()
        )
        monkeypatch.setenv("NOYRA_ARCHIVE_ENCRYPTION_KEY_ID", "public-lifecycle-test")
        # Subject-scoped archive roots follow the production resolver contract.
        root = tmp_path / "subject" / "cold"
        writer = EventPayloadArchive(kernel.database, root, subject_id=kernel.subject_id)
        writer.archive_cold(kernel.subject_id, older_than_days=30)
        if legacy_layout:
            writer.root.parent.rename(writer.root.parent.with_name(kernel.subject_id))
        provider_root = (
            writer.root if not legacy_layout else root.parent / kernel.subject_id / "cold"
        )
        existing = EventPayloadArchive(kernel.database, provider_root, create_root=False)
        tree = sorted(str(p.relative_to(tmp_path)) for p in (tmp_path / "subject").rglob("*"))
        page = PublicArchive(kernel.database).page(
            kernel.subject_id, kind="lifecycle", until="2020-01-02T00:00:00Z"
        )
        assert page["items"][0]["id"] == event.event_id
        assert page["items"][0]["details"] == {"from": "active", "to": "paused"}
        assert (
            sorted(str(p.relative_to(tmp_path)) for p in (tmp_path / "subject").rglob("*")) == tree
        )
        with kernel.database.connection() as connection:
            key = connection.execute(
                "SELECT payload_archive_key FROM events WHERE event_id=?", (event.event_id,)
            ).fetchone()[0]
        assert existing.provider.get(key)
        monkeypatch.delenv("NOYRA_ARCHIVE_ENCRYPTION_KEY")
        with pytest.raises(IntegrityError):
            PublicArchive(kernel.database).page(
                kernel.subject_id, kind="lifecycle", until="2020-01-02T00:00:00Z"
            )
    finally:
        kernel.close()


def test_lifecycle_filtered_pagination_scans_until_matching_page(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    events = EventStore(kernel.database)
    ids = []
    for index in range(8):
        record = events.append(
            kernel.subject_id,
            "lifecycle_transition",
            "test",
            {"from": "active", "to": "paused" if index % 3 == 0 else "active"},
            privacy_level="public_status",
            occurred_at=f"2020-01-0{index + 1}T00:00:00Z",
        )
        if index % 3 == 0:
            ids.append(record.event_id)
    first = store.page(kernel.subject_id, kind="lifecycle", status="paused", limit=1)
    second = store.page(
        kernel.subject_id, kind="lifecycle", status="paused", limit=1, cursor=first["next_cursor"]
    )
    assert first["items"][0]["id"] == ids[-1]
    assert second["items"][0]["id"] == ids[-2]
    events.append(
        kernel.subject_id,
        "lifecycle_transition",
        "test",
        {"from": "future_state", "to": "active"},
        privacy_level="public_status",
    )
    with pytest.raises(IntegrityError):
        store.page(kernel.subject_id, kind="lifecycle", limit=1)


def test_behavior_checks_current_action_before_public_response(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    ledger = kernel.action_ledger
    action = ledger.prepare(kernel.subject_id, "observe", "test", "private-target", {})
    ledger.start(action.action_id)
    ledger.finish(action.action_id, "succeeded", {}, public_explanation="approved explanation")
    assert store.page(kernel.subject_id, kind="behavior")["items"]
    with kernel.database.transaction() as connection:
        connection.execute(
            "UPDATE actions SET result_json=? WHERE action_id=?",
            ('{"damaged":true}', action.action_id),
        )
    with pytest.raises(IntegrityError):
        store.page(kernel.subject_id, kind="behavior")


@pytest.mark.parametrize("timestamp", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"])
def test_boundary_timezone_conversion_is_invalid_input(
    archive: tuple[PublicArchive, SubjectKernel], timestamp: str
) -> None:
    store, kernel = archive
    with pytest.raises(ValueError):
        store.page(kernel.subject_id, since=timestamp)
    with pytest.raises(ValueError):
        store.publish(
            kernel.subject_id,
            publication(kind="sleep", details={"started_at": timestamp}),
            actor="operator",
        )


def test_query_scan_and_byte_budgets_reset_after_failure(
    archive: tuple[PublicArchive, SubjectKernel], monkeypatch: pytest.MonkeyPatch
) -> None:
    import noyra.interaction.public_archive as module
    from noyra.interaction import InteractionStore

    store, kernel = archive
    item = InteractionStore(kernel.database).send(
        kernel.subject_id, "public:local", "peer", "test text"
    )
    with kernel.database.transaction() as connection:
        template = dict(
            connection.execute(
                "SELECT * FROM interactions WHERE interaction_id=?", (item.interaction_id,)
            ).fetchone()
        )
        for index in range(300):
            row = {
                **template,
                "interaction_id": f"budget-{index}",
                "idempotency_key": f"budget-key-{index}",
            }
            connection.execute(
                f"INSERT INTO interactions({','.join(row)}) VALUES({','.join('?' for _ in row)})",
                tuple(row.values()),
            )
    with monkeypatch.context() as patch:
        patch.setattr(module, "MAX_PUBLIC_SQL_STEPS", 1000)
        with pytest.raises(module.PublicQueryBudgetExceeded):
            store.page(kernel.subject_id, kind="interaction", search="not present")
    with monkeypatch.context() as patch:
        patch.setattr(module, "MAX_PUBLIC_READ_BYTES", 1)
        with pytest.raises(module.PublicQueryBudgetExceeded):
            store.page(kernel.subject_id, kind="interaction")
    assert store.page(kernel.subject_id, kind="interaction", limit=1)["items"]


def test_revision_capacity_retains_idempotency_and_withdrawal_reserve(
    archive: tuple[PublicArchive, SubjectKernel], monkeypatch: pytest.MonkeyPatch
) -> None:
    import noyra.interaction.public_archive as module

    store, kernel = archive
    monkeypatch.setattr(module, "MAX_PUBLIC_REVISION_ROWS", 4)
    first = store.publish(kernel.subject_id, publication(), actor="operator")
    assert store.publish(kernel.subject_id, publication(), actor="operator") == first
    for revision in (1, 2):
        store.publish(
            kernel.subject_id,
            publication(title=f"edit-{revision}", expected_revision=revision),
            actor="operator",
        )
    with pytest.raises(module.PublicationCapacityError):
        store.publish(
            kernel.subject_id, publication(title="edit-3", expected_revision=3), actor="operator"
        )
    store.withdraw(kernel.subject_id, first["id"], 3, actor="operator")
    assert store.admin(kernel.subject_id)[0]["status"] == "withdrawn"
    with pytest.raises(module.PublicationCapacityError):
        store.publish(kernel.subject_id, publication(expected_revision=4), actor="operator")


def test_empty_search_counts_bytes_and_preserves_sqlite_case_semantics(
    archive: tuple[PublicArchive, SubjectKernel], monkeypatch: pytest.MonkeyPatch
) -> None:
    import noyra.interaction.public_archive as module
    from noyra.interaction import InteractionStore

    store, kernel = archive
    InteractionStore(kernel.database).send(
        kernel.subject_id, "public:local", "peer", "ASCII 范围 Ä"
    )
    assert store.page(kernel.subject_id, kind="interaction", search="ascii")["items"]
    assert store.page(kernel.subject_id, kind="interaction", search="范围")["items"]
    assert not store.page(kernel.subject_id, kind="interaction", search="ä")["items"]
    with monkeypatch.context() as patch:
        patch.setattr(module, "MAX_PUBLIC_READ_BYTES", 1)
        with pytest.raises(module.PublicQueryBudgetExceeded):
            store.page(kernel.subject_id, kind="interaction", search="no matching text")
    assert store.page(kernel.subject_id, kind="interaction", search="ASCII")["items"]


def test_revision_byte_cap_and_legacy_over_cap_allow_withdrawal(
    archive: tuple[PublicArchive, SubjectKernel], monkeypatch: pytest.MonkeyPatch
) -> None:
    import noyra.interaction.public_archive as module

    store, kernel = archive
    item = store.publish(kernel.subject_id, publication(), actor="operator")
    monkeypatch.setattr(module, "MAX_PUBLIC_REVISION_BYTES", 1)
    with pytest.raises(module.PublicationCapacityError):
        store.publish(
            kernel.subject_id, publication(title="change", expected_revision=1), actor="operator"
        )
    store.withdraw(kernel.subject_id, item["id"], 1, actor="operator")
    assert store.admin(kernel.subject_id)[0]["revision"] == 2


def test_schema92_upgrade_preserves_private_history_and_publishes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import noyra.core.database as schema
    from noyra.core import EventStore, IdentityStore

    with monkeypatch.context() as previous:
        previous.setattr(schema, "CURRENT_SCHEMA_VERSION", 92)
        old = schema.Database(tmp_path / "old.sqlite3")
        IdentityStore(old).ensure("historical-subject", content_hash("historical"))
        EventStore(old).append("historical-subject", "private_note", "test", {"content": "private"})
    upgraded = schema.Database(old.path)
    with upgraded.connection() as connection:
        assert connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()[0] == str(schema.CURRENT_SCHEMA_VERSION)
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM public_publications").fetchone()[0] == 0
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_sitemap_covers_multiple_pages_and_rereads_visibility(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    for i in range(121):
        store.publish(
            kernel.subject_id, publication(publication_id=f"sitemap-{i:03}"), actor="test"
        )
    items = store.sitemap_items(kernel.subject_id)
    assert {item["id"] for item in items if item["kind"] == "goal"} == {
        f"sitemap-{i:03}" for i in range(121)
    }
    store.withdraw(kernel.subject_id, "sitemap-000", 1, actor="test")
    assert "sitemap-000" not in {item["id"] for item in store.sitemap_items(kernel.subject_id)}


def test_cold_segment_pages_continue_without_skips_or_filtered_false_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This tests continuation/visibility, not process-startup performance.
    # A loaded runner can spend the normal query budget importing a spawned
    # worker. Keep runtime's 2s cap unchanged; physical timeout/reaping is
    # independently tested in test_public_cold_reader.py.
    monkeypatch.setattr("noyra.interaction.public_archive.MAX_PUBLIC_QUERY_SECONDS", 10.0)
    monkeypatch.setenv("NOYRA_ARCHIVE_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"S" * 32).decode())
    monkeypatch.setenv("NOYRA_ARCHIVE_ENCRYPTION_KEY_ID", "segment-continuation")
    kernel = SubjectKernel(tmp_path / "db.sqlite3", "segment-test", content_hash("segments"))
    try:
        kernel.boot()
        kernel.orient()
        kernel.activate()
        cold = EventPayloadArchive(
            kernel.database, tmp_path / "subject" / "cold", subject_id=kernel.subject_id
        )
        ids = []
        for i in range(5):
            row = EventStore(kernel.database).append(
                kernel.subject_id,
                "lifecycle_transition",
                "test",
                {"from": "active", "to": "paused" if i == 0 else "active"},
                privacy_level="public_status",
                occurred_at=f"2020-01-0{i + 1}T00:00:00+00:00",
            )
            ids.append(row.event_id)
            cold.archive_cold(kernel.subject_id, older_than_days=30, limit=1)
        store = PublicArchive(kernel.database)
        for kind, status in [("lifecycle", ""), ("lifecycle", "paused"), ("all", "")]:
            actual: list[str] = []
            cursor, pages = None, 0
            while True:
                result = store.page(
                    kernel.subject_id,
                    kind=kind,
                    status=status,
                    until="2020-01-06T00:00:00Z",
                    cursor=cursor,
                )
                actual.extend(item["id"] for item in result["items"])
                pages += 1
                cursor = result["next_cursor"]
                if cursor is None:
                    break
                assert pages <= 5
            assert actual == ([ids[0]] if status else ids[::-1])
        tokens = store.sitemap_partitions(kernel.subject_id)
        items = [
            item for token in tokens for item in store.sitemap_partition(kernel.subject_id, token)
        ]
        assert set(ids) <= {item["id"] for item in items}
        assert len(items) == len({(item["kind"], item["id"]) for item in items})
        from noyra.interaction.public_archive import PublicQueryBudgetExceeded
        from noyra.interaction.public_cold_reader import COLD_READ_SLOTS

        assert COLD_READ_SLOTS.acquire(False) and COLD_READ_SLOTS.acquire(False)
        try:
            with pytest.raises(PublicQueryBudgetExceeded, match="admission"):
                store.page(kernel.subject_id, kind="lifecycle", identifier=ids[0])
        finally:
            COLD_READ_SLOTS.release()
            COLD_READ_SLOTS.release()
        assert store.page(kernel.subject_id, kind="lifecycle", identifier=ids[0])["items"]
    finally:
        kernel.close()


def test_partitioned_sitemap_exceeds_old_thousand_record_ceiling(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    store, kernel = archive
    store.publish(kernel.subject_id, publication(publication_id="large-sitemap-base"), actor="test")
    # Build hash-valid synthetic current rows in one transaction. This test
    # exercises anonymous capacity, not the separately tested write ledger.
    with kernel.database.transaction() as connection:
        template = dict(connection.execute("SELECT * FROM public_publications").fetchone())
        for i in range(1001):
            row = {**template, "publication_id": f"large-sitemap-{i:04}"}
            row.pop("state_hash")
            row["state_hash"] = content_hash(row)
            connection.execute(
                f"INSERT INTO public_publications ({','.join(row)}) "
                f"VALUES ({','.join('?' for _ in row)})",
                tuple(row.values()),
            )
    tokens = store.sitemap_partitions(kernel.subject_id)
    items = [item for token in tokens for item in store.sitemap_partition(kernel.subject_id, token)]
    assert len([item for item in items if item["kind"] == "goal"]) == 1002
    with pytest.raises(ValueError):
        store.sitemap_partition("other-subject", tokens[0])
    with pytest.raises(ValueError):
        store.sitemap_partition(kernel.subject_id, "not-a-token")
    assert all(
        kernel.subject_id.encode() not in base64.urlsafe_b64decode(token) for token in tokens
    )
    assert all(b"large-sitemap" not in base64.urlsafe_b64decode(token) for token in tokens)
    sealed = bytearray(base64.urlsafe_b64decode(tokens[0]))
    sealed[-1] ^= 1
    with pytest.raises(ValueError):
        store.sitemap_partition(kernel.subject_id, base64.urlsafe_b64encode(sealed).decode())
    assert PublicArchive(kernel.database).sitemap_partition(kernel.subject_id, tokens[0])
    assert store.sitemap_partitions(kernel.subject_id) == tokens


def test_overview_keeps_public_writing_visible_after_stage_changes(
    archive: tuple[PublicArchive, SubjectKernel],
) -> None:
    from noyra.interaction import PublicDiaryStore
    from noyra.sleep import SleepEngine, SleepReflectionPlan

    store, kernel = archive
    sleep = SleepEngine(kernel.database, kernel.subject_id)
    run = sleep.start("subject_choice", "PRIVATE-REST-REASON")
    sleep.begin_reflection(run.sleep_id)
    body = "公开日记的一段文字。" * 100
    sleep.commit_reflection(
        run.sleep_id,
        SleepReflectionPlan(summary="PRIVATE-REFLECTION", public_diary_candidate=body),
    )
    sleep.enter_deep_sleep(run.sleep_id)
    sleep.wake(run.sleep_id, "fixture", force=True)
    sleep.complete_wake(run.sleep_id)
    diary = PublicDiaryStore(kernel.database).publish(
        kernel.subject_id, run.sleep_id, "从一段文字读起", body
    )
    for _ in range(5):
        EventStore(kernel.database).append(
            kernel.subject_id,
            "lifecycle_transition",
            "fixture",
            {"from": "active", "to": "paused"},
            privacy_level="public_status",
        )
    overview = store.overview(kernel.subject_id)
    assert len(overview["recent"]) == 3
    assert all(item["kind"] == "lifecycle" for item in overview["recent"])
    assert [item["id"] for item in overview["writing"]] == [diary.entry_id]
    assert overview["writing"][0]["body"] == ""
    assert overview["writing"][0]["provenance"] == "subject"
    assert len(overview["writing"][0]["summary"]) <= 300
    assert "PRIVATE-" not in str(overview)
