from __future__ import annotations

import json
import random
import sqlite3
import tempfile
import tracemalloc
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Self, TypedDict, cast
from unittest.mock import patch

import noyra.mind.retrieval as retrieval_module
from noyra.core import Database, EventStore, IdentityStore
from noyra.core.types import canonical_json, content_hash, strict_json_loads
from noyra.mind import (
    BoundedRetrievalConfig,
    HybridRetrievalWeights,
    MemoryEmbeddingIndex,
    MemoryStore,
)


class TopicFixture(TypedDict):
    content_term: str
    query_term: str


class RetrievalFixture(TypedDict):
    version: int
    seed: int
    topics: list[TopicFixture]
    memories_per_topic: int
    candidate_limits: list[int]
    recall_at: int
    minimum_recall_curve: list[float]
    approved_candidate_limit: int
    approved_recall_floor: float
    large_profile_embeddings: int
    large_profile_candidate_limit: int
    large_profile_max_selects: int
    large_profile_max_json_decodes: int
    large_profile_max_peak_bytes: int
    large_profile_recall_candidate_limit: int
    large_profile_recall_selects: int


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "synthetic" / "p1_09_retrieval_quality.json"


def _load_fixture() -> RetrievalFixture:
    raw: object = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError("P1-09 retrieval fixture must be an object")
    return cast(RetrievalFixture, raw)


class TrackingDatabase(Database):
    def __init__(self: Self, path: Path | str) -> None:
        self.capture_statements = False
        self.statements: list[str] = []
        super().__init__(path)

    def _connect(self: Self) -> sqlite3.Connection:
        connection = super()._connect()
        if self.capture_statements:
            connection.set_trace_callback(self.statements.append)
        return connection


class TopicEmbedding:
    name = "p1-09-topic-embedding"

    def __init__(self: Self, topics: Sequence[TopicFixture]) -> None:
        self.topics = tuple(topics)
        self.calls: list[tuple[str, ...]] = []

    def embed(self: Self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(tuple(texts))
        vectors: list[list[float]] = []
        for text in texts:
            normalized = text.casefold()
            vector = [0.0] * len(self.topics)
            for index, topic in enumerate(self.topics):
                if topic["content_term"] in normalized or topic["query_term"] in normalized:
                    vector[index] = 1.0
                    break
            vectors.append(vector)
        return vectors


class ConstantEmbedding:
    name = "p1-09-large-embedding"

    def __init__(self: Self, dimensions: int = 64) -> None:
        self.vector = [1.0, *([0.0] * (dimensions - 1))]
        self.calls: list[tuple[str, ...]] = []

    def embed(self: Self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(tuple(texts))
        return [list(self.vector) for _ in texts]


class RecordingMemoryEmbeddingIndex(MemoryEmbeddingIndex):
    def __init__(self: Self, database: Database, provider: TopicEmbedding) -> None:
        super().__init__(database, provider)
        self.candidate_counts: list[int] = []

    def similarities(
        self: Self,
        subject_id: str,
        query: str,
        candidate_memory_ids: Iterable[str],
    ) -> dict[str, float]:
        candidates = tuple(candidate_memory_ids)
        self.candidate_counts.append(len(candidates))
        return super().similarities(subject_id, query, candidates)


def _quality_curve(
    database: Database,
    subject_id: str,
    index: MemoryEmbeddingIndex,
    fixture: RetrievalFixture,
) -> list[float]:
    weights = HybridRetrievalWeights(
        lexical=0.2,
        semantic=0.8,
        salience=0.0,
        confidence=0.0,
        recency=0.0,
        access=0.0,
        entity=0.0,
        temporal=0.0,
        causal=0.0,
    )
    curve: list[float] = []
    recall_at = fixture["recall_at"]
    for candidate_limit in fixture["candidate_limits"]:
        store = MemoryStore(
            database,
            embedding_index=index,
            retrieval_weights=weights,
            retrieval_config=BoundedRetrievalConfig(
                candidate_limit=candidate_limit,
                fts_candidate_limit=candidate_limit,
                fallback_candidate_limit=0,
            ),
        )
        relevant = 0
        for topic in fixture["topics"]:
            recalls = store.recall(
                subject_id,
                f"shared context {topic['query_term']} analysis",
                context_type="p1-09-quality",
                context_id=f"candidates-{candidate_limit}-{topic['query_term']}",
                limit=recall_at,
                record_access=False,
            )
            relevant += sum(
                topic["content_term"] in recall.memory.content.casefold() for recall in recalls
            )
        denominator = len(fixture["topics"]) * recall_at
        curve.append(relevant / denominator)
    return curve


def test_memory_type_is_applied_before_fts_and_fallback_limits(tmp_path: Path) -> None:
    db = Database(tmp_path / "filter.sqlite3")
    subject = "Noyra-filter"
    IdentityStore(db).ensure(subject, content_hash(subject))
    event = EventStore(db).append(subject, "evidence", "test", {"seed": 1})
    store = MemoryStore(db)
    wanted = store.create(
        subject,
        "semantic",
        "longer example from target evidence",
        salience=0.9,
        confidence=0.9,
        source_event_ids=(event.event_id,),
    )
    store.create(
        subject,
        "episodic",
        "target target",
        salience=0.9,
        confidence=0.9,
        source_event_ids=(event.event_id,),
    )
    for fts in (0, 1):
        worker = MemoryStore(
            db,
            retrieval_config=BoundedRetrievalConfig(
                candidate_limit=1, fts_candidate_limit=fts, fallback_candidate_limit=1 - fts
            ),
        )
        diagnostic: dict[str, str] = {}
        result = worker.recall(
            subject,
            "target",
            context_type="test",
            context_id="one",
            memory_types=("semantic",),
            diagnostics=diagnostic,
            record_access=False,
        )
        assert diagnostic["fts"] == ("matched" if fts else "disabled")
        assert diagnostic["semantic"] == "disabled"
        assert [r.memory.memory_id for r in result] == [wanted.memory_id]


def test_chinese_overlap_is_bounded_and_does_not_split_english_words() -> None:
    first, second = "长期目标的进展", "记录长期目标进展与新发现"
    assert (
        MemoryStore._lexical_score(
            MemoryStore._tokens(first), MemoryStore._tokens(second), first, second
        )
        > 0
    )
    assert MemoryStore._tokens("State-of-the-art") == {"state", "of", "the", "art"}
    assert len(MemoryStore._tokens("研究进展" * 1000)) < 32


def test_bounded_retrieval_has_deterministic_recall_curve_and_approved_floor() -> None:
    fixture = _load_fixture()
    assert fixture["version"] == 1
    topic_indexes = [
        index
        for index in range(len(fixture["topics"]))
        for _ in range(fixture["memories_per_topic"])
    ]
    first_order = list(topic_indexes)
    second_order = list(topic_indexes)
    random.Random(fixture["seed"]).shuffle(first_order)
    random.Random(fixture["seed"]).shuffle(second_order)
    assert first_order == second_order

    with tempfile.TemporaryDirectory() as directory:
        database = Database(Path(directory) / "quality.sqlite3")
        subject_id = "Noyra-p1-09-quality"
        IdentityStore(database).ensure(subject_id, content_hash({"seed": fixture["seed"]}))
        event = EventStore(database).append(
            subject_id,
            "retrieval-benchmark",
            "test",
            {"fixture_version": fixture["version"], "seed": fixture["seed"]},
        )
        store = MemoryStore(database)
        for ordinal, topic_index in enumerate(first_order):
            topic = fixture["topics"][topic_index]
            store.create(
                subject_id,
                "semantic",
                f"shared context {topic['content_term']} evidence item {ordinal}",
                salience=0.5,
                confidence=0.8,
                source_event_ids=(event.event_id,),
            )
        provider = TopicEmbedding(fixture["topics"])
        index = RecordingMemoryEmbeddingIndex(database, provider)
        assert index.rebuild_missing(subject_id, limit=2_000) == len(first_order)

        curve = _quality_curve(database, subject_id, index, fixture)
        expected_candidate_counts = [
            candidate_limit
            for candidate_limit in fixture["candidate_limits"]
            for _ in fixture["topics"]
        ]
        assert index.candidate_counts == expected_candidate_counts
        assert curve == _quality_curve(database, subject_id, index, fixture)
        assert index.candidate_counts == expected_candidate_counts * 2
        assert curve == sorted(curve)
        assert all(
            actual >= minimum
            for actual, minimum in zip(
                curve,
                fixture["minimum_recall_curve"],
                strict=True,
            )
        )
        approved_index = fixture["candidate_limits"].index(fixture["approved_candidate_limit"])
        assert curve[approved_index] >= fixture["approved_recall_floor"]


def test_large_embedding_table_scores_one_hard_bounded_candidate_query() -> None:
    fixture = _load_fixture()
    with tempfile.TemporaryDirectory() as directory:
        database = TrackingDatabase(Path(directory) / "large.sqlite3")
        subject_id = "Noyra-p1-09-large"
        IdentityStore(database).ensure(subject_id, content_hash({"seed": "p1-09-large"}))
        row_count = fixture["large_profile_embeddings"]
        memory_ids = [f"mem-p1-09-{index:06d}" for index in range(row_count)]
        timestamp = "2026-08-17T00:00:00.000+00:00"
        memory_rows: list[tuple[object, ...]] = []
        for row_index, memory_id in enumerate(memory_ids):
            content = f"bounded retrieval corpus item {row_index}"
            memory_rows.append(
                (
                    memory_id,
                    subject_id,
                    "semantic",
                    content,
                    content_hash(content),
                    content_hash(
                        {
                            "content": content,
                            "salience": 0.5,
                            "confidence": 0.8,
                            "status": "active",
                        }
                    ),
                    0.5,
                    0.8,
                    "private",
                    "active",
                    1,
                    timestamp,
                    timestamp,
                )
            )
        provider = ConstantEmbedding()
        vector_json = canonical_json(provider.vector)
        vector_hash = content_hash(provider.vector)
        embedding_rows = [
            (
                memory_id,
                subject_id,
                provider.name,
                len(provider.vector),
                vector_json,
                vector_hash,
                timestamp,
            )
            for memory_id in memory_ids
        ]
        with database.transaction() as connection:
            connection.executemany(
                "INSERT INTO memories(memory_id, subject_id, memory_type, content, content_hash, "
                "state_hash, salience, confidence, privacy_level, status, current_revision, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                memory_rows,
            )
            connection.executemany(
                "INSERT INTO memory_embeddings(memory_id, subject_id, provider, dimensions, "
                "vector_json, vector_hash, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                embedding_rows,
            )
            connection.executemany(
                "INSERT INTO memory_embedding_inputs(memory_id, content_hash) VALUES (?, ?)",
                ((row[0], row[4]) for row in memory_rows),
            )
        del memory_rows, embedding_rows

        decode_count = 0
        original_decoder = strict_json_loads

        def counting_decoder(value: str) -> Any:
            nonlocal decode_count
            decode_count += 1
            return original_decoder(value)

        database.statements.clear()
        database.capture_statements = True
        embedding_index = MemoryEmbeddingIndex(database, provider)
        tracemalloc.start()
        try:
            with patch.object(
                retrieval_module,
                "strict_json_loads",
                side_effect=counting_decoder,
            ):
                scores = embedding_index.similarities(subject_id, "bounded query", memory_ids)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            database.capture_statements = False

        candidate_limit = fixture["large_profile_candidate_limit"]
        assert candidate_limit == retrieval_module.MAX_SEMANTIC_CANDIDATES
        assert len(scores) == candidate_limit
        assert decode_count == fixture["large_profile_max_json_decodes"]
        assert provider.calls == [("bounded query",)]
        semantic_selects = [
            statement
            for statement in database.statements
            if statement.lstrip().upper().startswith("SELECT")
            and "FROM MEMORY_EMBEDDINGS" in statement.upper()
        ]
        assert len(semantic_selects) == fixture["large_profile_max_selects"]
        assert "MEMORY_ID IN (" in semantic_selects[0].upper()
        assert "INDEXED BY SQLITE_AUTOINDEX_MEMORY_EMBEDDINGS_1" in semantic_selects[0].upper()
        with database.connection() as connection:
            query_plan = [
                str(row["detail"])
                for row in connection.execute(
                    f"EXPLAIN QUERY PLAN {semantic_selects[0]}"
                ).fetchall()
            ]
        assert any(
            "sqlite_autoindex_memory_embeddings_1 (memory_id=?)" in detail for detail in query_plan
        )
        assert peak_bytes <= fixture["large_profile_max_peak_bytes"]

        database.statements.clear()
        database.capture_statements = True
        recall_candidate_limit = fixture["large_profile_recall_candidate_limit"]
        store = MemoryStore(
            database,
            embedding_index=embedding_index,
            retrieval_config=BoundedRetrievalConfig(
                candidate_limit=recall_candidate_limit,
                fts_candidate_limit=recall_candidate_limit,
                fallback_candidate_limit=0,
            ),
        )
        try:
            recalls = store.recall(
                subject_id,
                "bounded retrieval",
                context_type="p1-09-large",
                context_id="end-to-end",
                limit=8,
                record_access=False,
            )
        finally:
            database.capture_statements = False
        assert len(recalls) == 8
        assert provider.calls == [("bounded query",), ("bounded retrieval",)]
        recall_selects = [
            statement
            for statement in database.statements
            if statement.lstrip().upper().startswith("SELECT")
        ]
        assert len(recall_selects) == fixture["large_profile_recall_selects"]
        final_select = next(
            statement for statement in recall_selects if "FROM MEMORIES M" in statement.upper()
        )
        assert "INDEXED BY SQLITE_AUTOINDEX_MEMORIES_1" in final_select.upper()
        with database.connection() as connection:
            final_plan = [
                str(row["detail"])
                for row in connection.execute(f"EXPLAIN QUERY PLAN {final_select}").fetchall()
            ]
        assert any("sqlite_autoindex_memories_1 (memory_id=?)" in detail for detail in final_plan)


def test_duplicate_fts_hits_do_not_spend_fallback_slots(tmp_path: Path) -> None:
    db = Database(tmp_path / "pool.sqlite3")
    subject = "pool"
    IdentityStore(db).ensure(subject, content_hash(subject))
    event = EventStore(db).append(subject, "evidence", "test", {})
    store = MemoryStore(
        db,
        retrieval_config=BoundedRetrievalConfig(
            candidate_limit=4, fts_candidate_limit=2, fallback_candidate_limit=2
        ),
    )
    ids = [
        store.create(
            subject,
            "semantic",
            text,
            salience=0.6,
            confidence=0.8,
            source_event_ids=(event.event_id,),
        ).memory_id
        for text in ("older", "middle", "hit1", "hit2")
    ]
    assert (
        store._candidate_memory_ids(subject, {ids[3]: 1.0, ids[2]: 0.7}, {"semantic"}) == ids[::-1]
    )


def test_mixed_script_local_ranking_and_channel_recovery(tmp_path: Path) -> None:
    import pytest

    from noyra.core.admission import OperationInvalidated
    from noyra.model.errors import EmbeddingProviderError

    db = Database(tmp_path / "channels.sqlite3")
    subject = "channels"
    IdentityStore(db).ensure(subject, content_hash(subject))
    event = EventStore(db).append(subject, "evidence", "test", {})
    index = MemoryEmbeddingIndex(db, ConstantEmbedding())
    store = MemoryStore(db, embedding_index=index)
    diag: dict[str, str] = {}

    def recall() -> list[str]:
        return [
            item.memory.memory_id
            for item in store.recall(
                subject,
                "GPU故障",
                context_type="fixture",
                context_id="read",
                record_access=False,
                diagnostics=diag,
            )
        ]

    with patch.object(index, "similarities") as empty:
        assert recall() == []
        empty.assert_not_called()
    assert diag["semantic"] == "no_candidates"
    ids = [
        store.create(
            subject,
            "semantic",
            text,
            salience=0.5,
            confidence=0.8,
            source_event_ids=(event.event_id,),
        ).memory_id
        for text in ("排查 GPU 的故障", "CPU 的耗电记录")
    ]
    with patch.object(
        index,
        "similarities",
        side_effect=[
            EmbeddingProviderError("private", usage_unknown=True),
            {ids[0]: 0.9},
            OperationInvalidated("stale"),
            sqlite3.DatabaseError("corruption"),
        ],
    ):
        assert recall()[0] == ids[0] and diag["semantic"] == "provider_unavailable"
        assert "private" not in str(diag)
        assert recall()[0] == ids[0] and diag["semantic"] == "matched"
        with pytest.raises(OperationInvalidated):
            recall()
        with pytest.raises(sqlite3.DatabaseError):
            recall()
    assert not store.access_history(ids[0])


def test_local_language_ranking_with_fixed_candidate_budget(tmp_path: Path) -> None:
    db = Database(tmp_path / "language.sqlite3")
    subject = "language"
    IdentityStore(db).ensure(subject, content_hash(subject))
    event = EventStore(db).append(subject, "evidence", "test", {})
    # The target for each query is its paired document. Keep metadata equal,
    # disable semantic/FTS reranking and mix confusable distractors in one pool.
    pairs = [
        ("GPU故障", "维修 GPU 的故障"),
        ("CPU温度", "记录 CPU 的温度"),
        ("SQLite备份", "定期备份 SQLite 数据"),
        ("HTTP请求", "HTTP 网络请求处理"),
        ("中文语序调整", "调整中文语序的示例"),
        ("长期记忆检索", "检索长期记忆的方法"),
        ("coral reefs", "healthy coral reefs"),
        ("solar energy", "renewable solar energy"),
        ("GPU温度", "GPU 的温度变化"),
        ("CPU故障", "排查 CPU 的故障"),
        ("HTTP超时", "HTTP 的超时策略"),
        ("SQLite索引", "维护 SQLite 的索引"),
    ]
    store = MemoryStore(
        db,
        clock=lambda: "2026-01-01T00:00:00+00:00",
        retrieval_config=BoundedRetrievalConfig(
            candidate_limit=12, fts_candidate_limit=0, fallback_candidate_limit=12
        ),
    )
    ids = [
        store.create(
            subject,
            "semantic",
            text,
            salience=0.5,
            confidence=0.8,
            source_event_ids=(event.event_id,),
        ).memory_id
        for _, text in pairs
    ]
    for i, (query, _) in enumerate(pairs):
        diagnostic: dict[str, str] = {}
        results = store.recall(
            subject,
            query,
            context_type="test",
            context_id=str(i),
            limit=8,
            record_access=False,
            diagnostics=diagnostic,
        )
        assert diagnostic["candidate_count"] == "12"
        assert results[0].memory.memory_id == ids[i], query


def test_multilingual_term_ranking_against_shared_distractors(tmp_path: Path) -> None:
    db = Database(tmp_path / "terms.sqlite3")
    subject = "terms"
    IdentityStore(db).ensure(subject, content_hash(subject))
    event = EventStore(db).append(subject, "evidence", "test", {})
    pairs = [
        ("GPU故障", "显卡失灵"),
        ("中央处理器温度", "CPU 温度"),
        ("AI推理", "人工智能推理"),
        ("显卡温度", "GPU 温度"),
        ("CPU失灵", "中央处理器故障"),
        ("人工智能训练", "AI 训练"),
        ("数据库故障", "数据库失灵"),
        ("显卡驱动", "GPU 驱动"),
        ("solar energy", "solar energy storage"),
        ("ocean currents", "ocean currents forecast"),
        ("GPU 42", "GPU 42 driver"),
        ("GPU 420", "GPU 420 driver"),
    ]
    texts = [text for _, text in pairs] + ["RAID推理", "GPU2驱动", "solar forecast", "ocean energy"]
    store = MemoryStore(db, clock=lambda: "2026-01-01T00:00:00+00:00")
    numbers = iter(range(2 * len(texts)))
    with patch(
        "noyra.mind.memory.new_id", side_effect=lambda prefix: f"{prefix}_{next(numbers):032x}"
    ):
        ids = [
            store.create(
                subject,
                "semantic",
                text,
                salience=0.5,
                confidence=0.8,
                source_event_ids=(event.event_id,),
            ).memory_id
            for text in texts
        ]
    for fts in (0, 8):
        store = MemoryStore(
            db,
            clock=lambda: "2026-01-01T00:00:00+00:00",
            retrieval_config=BoundedRetrievalConfig(
                candidate_limit=16, fts_candidate_limit=fts, fallback_candidate_limit=16
            ),
        )
        ranks = []
        for i, (query, _) in enumerate(pairs):
            diag: dict[str, str] = {}
            hits = store.recall(
                subject,
                query,
                context_type="test",
                context_id=str(i),
                limit=8,
                record_access=False,
                diagnostics=diag,
            )
            assert diag["candidate_count"] == "16"
            ranks.append(
                next((j for j, hit in enumerate(hits, 1) if hit.memory.memory_id == ids[i]), 0)
            )
        assert ranks == [1] * len(pairs)


def test_phrase_ties_preserve_counterevidence_and_explicit_negative_queries(tmp_path: Path) -> None:
    db = Database(tmp_path / "phrases.sqlite3")
    subject = "phrases"
    IdentityStore(db).ensure(subject, content_hash(subject))
    event = EventStore(db).append(subject, "evidence", "test", {})
    store = MemoryStore(
        db,
        clock=lambda: "2026-01-01T00:00:00+00:00",
        retrieval_config=BoundedRetrievalConfig(
            candidate_limit=4, fts_candidate_limit=0, fallback_candidate_limit=4
        ),
    )
    numbers = iter(range(8))
    texts = ["南门未开放", "南门已开放", "train not delayed", "train delayed"]
    with patch(
        "noyra.mind.memory.new_id", side_effect=lambda prefix: f"{prefix}_{next(numbers):032x}"
    ):
        for text in texts:
            store.create(
                subject,
                "semantic",
                text,
                salience=0.5,
                confidence=0.8,
                source_event_ids=(event.event_id,),
            )
    for query, expected, other in [
        ("南门开放", 1, 0),
        ("南门未开放", 0, 1),
        ("train delayed", 3, 2),
        ("train not delayed", 2, 3),
    ]:
        hits = store.recall(
            subject, query, context_type="test", context_id="phrase", record_access=False
        )
        assert hits[0].memory.content == texts[expected]
        assert texts[other] in [hit.memory.content for hit in hits]
    assert MemoryStore._phrase_pattern("哈" * 49) is None
