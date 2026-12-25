from __future__ import annotations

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


def test_topic_is_durable_deduplicated_and_matured() -> None:
    temp, kernel = case()
    try:
        store = ResearchTopicStore(
            kernel.database, "topic-test", clock=lambda: "2026-12-25T00:00:00+00:00"
        )
        first = store.ensure_from_question("  Why do readings drift? ", source_ids=("agenda-1",))
        second = store.ensure_from_question("Why do readings drift?", source_ids=("agenda-2",))
        assert first.topic_id == second.topic_id
        store.link(first.topic_id, "observation", "obs-1")
        store.advance(
            first.topic_id,
            status="candidate",
            source_count=2,
            hypothesis_count=2,
            conflict_score=0.5,
            testability=0.8,
            information_gain=0.8,
            resource_cost=0.3,
            reason="two independent observations and competing explanations",
        )
        assert store.candidate_ready(first.topic_id)
        record = store.list()[0]
        assert record.status == "candidate" and record.current_revision == 2
        assert store.verify_integrity() == 1
    finally:
        kernel.close()
        temp.cleanup()


def test_topic_lifecycle_does_not_reopen_terminal_or_mutate_history() -> None:
    temp, kernel = case()
    try:
        store = ResearchTopicStore(kernel.database, "topic-test")
        record = store.ensure_from_question("Is this testable?")
        store.advance(record.topic_id, status="withdrawn", reason="insufficient evidence")
        with pytest.raises(IntegrityError):
            store.advance(record.topic_id, status="candidate", reason="silent reopening")
        assert store.verify_integrity() == 1
        assert store.verify_integrity() == 1
    finally:
        kernel.close()
        temp.cleanup()


def test_normalization_keeps_distinct_questions_distinct() -> None:
    assert normalize_question(" Why   do readings drift?! ") == "why do readings drift"
    assert fingerprint("s", "a") != fingerprint("s", "b")
