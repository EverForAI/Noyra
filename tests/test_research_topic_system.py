from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import pytest

from noyra.cognition.topic_system import ResearchTopicStore, fingerprint, normalize_question
from noyra.core import SubjectKernel
from noyra.core.errors import IntegrityError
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
        store.withdraw(record.topic_id, "insufficient evidence")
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
