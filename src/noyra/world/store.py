from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from noyra.core.cognitive_waits import cancel_terminal_waits
from noyra.core.database import Database
from noyra.core.errors import IntegrityError, NotFoundError
from noyra.core.events import EventStore
from noyra.core.types import canonical_json, content_hash, new_id, strict_json_loads, utc_now
from noyra.mind.causal import CausalStore

from .errors import ObservationBudgetError, WorldStateConflictError
from .feed import FEED_FINGERPRINT_VERSION, FeedItem, feed_content
from .injection import INJECTION_CLASSIFIER_VERSION, classify_external_text
from .observation_archive import ObservationContentArchive
from .poll import SourcePollStore
from .source import canonical_public_url
from .types import (
    ClaimEvidenceAssessment,
    ClaimEvidenceRecord,
    ClaimEvidenceSummary,
    ClaimProposal,
    ClaimRecord,
    FetchedDocument,
    ObservationRecord,
)

MAX_FEED_OBSERVATIONS_PER_POLL = 4


def url_host(value: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(value).hostname or "").casefold()


class ObservationStore:
    def __init__(self, database: Database):
        self.database = database
        self.events = EventStore(database)
        self.causal = CausalStore(database)
        self._content_archive: ObservationContentArchive | None = None
        self._content_archive_subject_id: str | None = None

    def record(
        self, subject_id: str, source_id: str, document: FetchedDocument
    ) -> tuple[ObservationRecord, bool]:
        with self.database.transaction() as connection:
            return self._record_connection(connection, subject_id, source_id, document)

    @staticmethod
    def _feed_item_batches(
        items: tuple[FeedItem, ...], max_content_chars: int | None
    ) -> tuple[tuple[FeedItem, ...], ...]:
        """Partition feed entries without splitting an entry or losing its tail."""
        if max_content_chars is None:
            return (items,)
        if max_content_chars < 1:
            raise ValueError("observation content budget must be positive")

        empty_size = len(feed_content(()))
        batches: list[tuple[FeedItem, ...]] = []
        current: list[FeedItem] = []
        current_size = empty_size
        for item in items:
            item_size = len(canonical_json(item.payload()))
            if empty_size + item_size > max_content_chars:
                raise ObservationBudgetError(
                    "a world feed item exceeds the configured cognition observation budget"
                )
            if current and current_size + 1 + item_size > max_content_chars:
                batches.append(tuple(current))
                current = []
                current_size = empty_size
            current.append(item)
            current_size += item_size + (1 if len(current) > 1 else 0)
        if current:
            batches.append(tuple(current))
        return tuple(batches)

    @staticmethod
    def _bounded_feed_parts(
        items: tuple[FeedItem, ...], budget: int
    ) -> tuple[tuple[FeedItem, ...], dict[tuple[str, str], FeedItem]]:
        """Lossless JSON fragments; each part retains its complete entry identity.

        A fragment is data, not a complete feed entry. Full-entry classification
        is retained for every part, including directives straddling a split.
        """
        parts: list[FeedItem] = []
        origins: dict[tuple[str, str], FeedItem] = {}
        for item in items:
            if len(feed_content((item,))) <= budget:
                parts.append(item)
                origins[(item.item_key, item.fingerprint)] = item
                continue
            raw = canonical_json(item.payload())
            offset = 0
            while offset < len(raw):

                def part(
                    end: int, *, start: int = offset, original: FeedItem = item, text: str = raw
                ) -> FeedItem:
                    metadata = canonical_json(
                        {
                            "format": "noyra-feed-fragment/v1",
                            "item_key": original.item_key,
                            "item_fingerprint": original.fingerprint,
                            "offset": start,
                            "total_chars": len(text),
                        }
                    )
                    payload = {
                        "title": "Partial feed entry (JSON fragment)",
                        "link": "",
                        "summary": text[start:end],
                        "body": metadata,
                    }
                    key = content_hash({"fragment": metadata, "budget": budget})
                    return FeedItem(key, content_hash(payload), **payload)

                low, high = offset, min(len(raw), offset + budget)
                while low < high:
                    middle = (low + high + 1) // 2
                    if len(feed_content((part(middle),))) <= budget:
                        low = middle
                    else:
                        high = middle - 1
                if low == offset:
                    raise ObservationBudgetError("feed fragment metadata exceeds input budget")
                fragment = part(low)
                parts.append(fragment)
                origins[(fragment.item_key, fragment.fingerprint)] = item
                offset = low
        return tuple(parts), origins

    def ingest(
        self,
        subject_id: str,
        source_id: str,
        document: FetchedDocument,
        *,
        max_content_chars: int | None = None,
        candidate_trial: bool = False,
        before_record: Callable[[], None] | None = None,
    ) -> tuple[ObservationRecord | None, bool]:
        """Commit bounded unseen entry batches and the poll heartbeat atomically.

        Legacy generic extraction did not preserve RSS entry boundaries. In
        that case the current bounded feed is interpreted once, honestly
        marked legacy_unavailable; never silently swallow potentially new
        entries, replay stored proposals, or alter old observations.

        Structured feeds use entry batches and explicit lossless fragments for
        oversized entries. A poll writes at most four observations; remaining
        versions stay unseen for later polls. Every acknowledged fragment is
        durable; only a complete entry gets its original version marked seen.
        """
        if content_hash(document.content) != document.content_hash:
            raise IntegrityError("fetched document content hash mismatch")
        prepared: tuple[FeedItem, ...] = ()
        origins: dict[tuple[str, str], FeedItem] = {}
        if document.feed_items is not None:
            if feed_content(document.feed_items) != document.content:
                raise IntegrityError("feed metadata does not match fetched content")
            budget = min(500_000, max_content_chars) if max_content_chars is not None else 500_000
            prepared, origins = self._bounded_feed_parts(document.feed_items, budget)
            max_content_chars = budget
        with self.database.transaction() as connection:
            if before_record is not None:
                before_record()
            self._validate_source(
                connection, subject_id, source_id, document, candidate_trial=candidate_trial
            )
            observation: ObservationRecord | None
            if document.feed_items is None:
                previous = SourcePollStore._read(connection, subject_id, source_id)
                had_legacy = (
                    connection.execute(
                        "SELECT 1 FROM observations WHERE subject_id=? AND source_id=? LIMIT 1",
                        (subject_id, source_id),
                    ).fetchone()
                    is not None
                )
                observation, created = self._record_connection(
                    connection, subject_id, source_id, document, candidate_trial=candidate_trial
                )
                # Mark a fresh baseline before insertion can look like legacy.
                SourcePollStore.complete(
                    connection,
                    subject_id,
                    source_id,
                    document.fetched_at,
                    outcome="changed" if created else "unchanged",
                )
                if previous is None and not had_legacy:
                    self._fresh_baseline(connection, subject_id, source_id)
                return observation, created
            items = prepared
            had_legacy = (
                connection.execute(
                    "SELECT 1 FROM observations WHERE subject_id=? AND source_id=? LIMIT 1",
                    (subject_id, source_id),
                ).fetchone()
                is not None
            )
            state = SourcePollStore._read(connection, subject_id, source_id)
            # Probe only current complete/fragment identities using the full PK.
            # A ten-entry unchanged feed should not load a 16K-entry cache.
            wanted = set(origins) | {(item.item_key, item.fingerprint) for item in origins.values()}
            seen_times = self._seen_times(connection, subject_id, source_id, wanted)
            seen = set(seen_times)
            unseen = tuple(
                item
                for item in items
                if (item.item_key, item.fingerprint) not in seen
                and (
                    origins[(item.item_key, item.fingerprint)].item_key,
                    origins[(item.item_key, item.fingerprint)].fingerprint,
                )
                not in seen
            )
            written: set[tuple[str, str]] = set()
            selected: tuple[ObservationRecord, bool] | None = None
            if unseen:
                batches = self._feed_item_batches(unseen, max_content_chars)[
                    :MAX_FEED_OBSERVATIONS_PER_POLL
                ]
                for batch in batches:
                    content = feed_content(batch)
                    # Classification must use the new subset only, never a signal
                    # carried solely by a previously seen entry in the same feed.
                    fields = tuple(
                        value
                        for item in batch
                        for value in origins[(item.item_key, item.fingerprint)].payload().values()
                    )
                    signals = classify_external_text(document.title or "", *fields)
                    candidate, created = self._record_connection(
                        connection,
                        subject_id,
                        source_id,
                        replace(
                            document,
                            content=content,
                            content_hash=content_hash(content),
                            injection_signals=signals,
                            feed_items=batch,
                        ),
                        candidate_trial=candidate_trial,
                    )
                    if selected is None and candidate.status == "new":
                        selected = (candidate, created)
                    for item in batch:
                        written.add((item.item_key, item.fingerprint))
                        connection.execute(
                            "INSERT INTO world_feed_seen(source_id,subject_id,fingerprint_version,"
                            "item_key,fingerprint,first_seen_at) VALUES (?,?,?,?,?,?)",
                            (
                                source_id,
                                subject_id,
                                FEED_FINGERPRINT_VERSION,
                                item.item_key,
                                item.fingerprint,
                                document.fetched_at,
                            ),
                        )
            # Only a fully durable entry is acknowledged as a complete version.
            # Completed fragment markers can then be compacted to its original key.
            groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for key, origin in origins.items():
                groups.setdefault((origin.item_key, origin.fingerprint), []).append(key)
            for original, keys in groups.items():
                if original in seen or not all(key in seen or key in written for key in keys):
                    continue
                if keys == [original]:
                    continue
                connection.executemany(
                    "DELETE FROM world_feed_seen WHERE source_id=? AND subject_id=? "
                    "AND fingerprint_version=? AND item_key=? AND fingerprint=?",
                    [(source_id, subject_id, FEED_FINGERPRINT_VERSION, *key) for key in keys],
                )
                connection.execute(
                    "INSERT INTO world_feed_seen(source_id,subject_id,fingerprint_version,"
                    "item_key,fingerprint,first_seen_at) VALUES (?,?,?,?,?,?)",
                    (
                        source_id,
                        subject_id,
                        FEED_FINGERPRINT_VERSION,
                        *original,
                        min(seen_times.get(key, document.fetched_at) for key in keys),
                    ),
                )
            SourcePollStore.complete(
                connection,
                subject_id,
                source_id,
                document.fetched_at,
                outcome="changed" if written else "unchanged",
                # Count every durably acknowledged identity, including parts.
                # This preserves retained <= lifetime identities during partial
                # ingestion and after compaction without weakening integrity.
                new_versions=len(written),
            )
            if state is None and not had_legacy:
                self._fresh_baseline(connection, subject_id, source_id)
            if written:
                SourcePollStore.prune(connection, source_id)
            return selected if selected is not None else (None, False)

    @staticmethod
    def _seen_times(
        connection: sqlite3.Connection,
        subject_id: str,
        source_id: str,
        wanted: set[tuple[str, str]],
    ) -> dict[tuple[str, str], str]:
        result: dict[tuple[str, str], str] = {}
        identities = sorted(wanted)
        # Stay well below legacy SQLite's parameter limit, even for large fragments.
        for offset in range(0, len(identities), 128):
            batch = identities[offset : offset + 128]
            placeholders = ",".join("(?,?)" for _ in batch)
            rows = connection.execute(
                f"WITH wanted(item_key,fingerprint) AS (VALUES {placeholders}) "
                "SELECT f.item_key,f.fingerprint,f.first_seen_at FROM wanted w "
                "JOIN world_feed_seen f ON f.source_id=? AND f.fingerprint_version=? "
                "AND f.item_key=w.item_key AND f.fingerprint=w.fingerprint WHERE f.subject_id=?",
                (
                    *[value for key in batch for value in key],
                    source_id,
                    FEED_FINGERPRINT_VERSION,
                    subject_id,
                ),
            )
            result.update({(str(row[0]), str(row[1])): str(row[2]) for row in rows})
        return result

    @staticmethod
    def _fresh_baseline(connection: sqlite3.Connection, subject_id: str, source_id: str) -> None:
        payload = SourcePollStore._read(connection, subject_id, source_id)
        if payload is None:
            raise IntegrityError("world poll state is missing before updating its baseline")
        payload["baseline"] = "fresh"
        connection.execute(
            "UPDATE world_poll_state SET baseline=?,state_hash=? "
            "WHERE source_id=? AND subject_id=?",
            ("fresh", content_hash(payload), source_id, subject_id),
        )

    @staticmethod
    def _validate_source(
        connection: sqlite3.Connection,
        subject_id: str,
        source_id: str,
        document: FetchedDocument,
        *,
        candidate_trial: bool = False,
    ) -> None:
        source = connection.execute(
            "SELECT * FROM world_sources WHERE source_id=? AND subject_id=?",
            (source_id, subject_id),
        ).fetchone()
        if source is None:
            raise NotFoundError("world source is missing or belongs to another subject")
        if source["status"] != "active" and not (
            candidate_trial and source["status"] == "candidate"
        ):
            raise WorldStateConflictError("observation source is not active")
        url = canonical_public_url(document.url)
        if url != document.url or url != source["url"]:
            raise WorldStateConflictError(
                "fetched document URL must match the canonical registered source"
            )

    def _record_connection(
        self,
        connection: sqlite3.Connection,
        subject_id: str,
        source_id: str,
        document: FetchedDocument,
        *,
        candidate_trial: bool = False,
    ) -> tuple[ObservationRecord, bool]:
        if len(document.content) > 500_000:
            raise ValueError("observation content exceeds the storage limit")
        self._validate_source(
            connection, subject_id, source_id, document, candidate_trial=candidate_trial
        )
        if content_hash(document.content) != document.content_hash:
            raise IntegrityError("fetched document content hash mismatch")
        existing = connection.execute(
            "SELECT * FROM observations WHERE subject_id = ? AND source_id = ? "
            "AND content_hash = ?",
            (subject_id, source_id, document.content_hash),
        ).fetchone()
        if existing is not None:
            return self._from_row(self._materialize_row(existing)), False
        if content_hash(document.content) != document.content_hash:
            raise IntegrityError("fetched document content hash mismatch")
        event = self.events._append_connection(
            connection,
            subject_id,
            "world_observation",
            "safe_web_reader",
            {
                "source_id": source_id,
                "url": document.url,
                "content_hash": document.content_hash,
                "media_type": document.media_type,
                "injection_signals": list(document.injection_signals),
                "injection_classifier_version": INJECTION_CLASSIFIER_VERSION,
                "feed_fingerprint_version": (
                    FEED_FINGERPRINT_VERSION if document.feed_items is not None else None
                ),
            },
            privacy_level="private",
            causal_parent_ids=(),
            occurred_at=document.fetched_at,
            event_id=None,
        )
        observation_id = new_id("obs")
        record_hash = self._record_hash(source_id, event.event_id, document)
        connection.execute(
            """INSERT INTO observations(
                observation_id, subject_id, source_id, event_id, canonical_url,
                title, content, content_hash, media_type, injection_signals_json,
                record_hash,
                http_etag, http_last_modified, fetched_at, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new')""",
            (
                observation_id,
                subject_id,
                source_id,
                event.event_id,
                document.url,
                document.title,
                document.content,
                document.content_hash,
                document.media_type,
                canonical_json(list(document.injection_signals)),
                record_hash,
                document.etag,
                document.last_modified,
                document.fetched_at,
            ),
        )
        now = utc_now()
        connection.execute(
            """INSERT INTO observation_status_transitions(
                transition_id, observation_id, from_status, to_status,
                reason, state_hash, created_at
            ) VALUES (?, ?, NULL, 'new', 'observation recorded', ?, ?)""",
            (
                new_id("ostr"),
                observation_id,
                self._transition_hash(None, "new", "observation recorded"),
                now,
            ),
        )
        self.causal._add_connection(
            connection,
            subject_id,
            "event",
            event.event_id,
            "recorded_as",
            "observation",
            observation_id,
            strength=1,
            metadata={"source_id": source_id},
        )
        row = connection.execute(
            "SELECT * FROM observations WHERE observation_id = ? AND subject_id = ?",
            (observation_id, subject_id),
        ).fetchone()
        return self._from_row(self._materialize_row(row)), True

    def get(self, observation_id: str, *, subject_id: str) -> ObservationRecord:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM observations WHERE observation_id = ? AND subject_id = ?",
                (observation_id, subject_id),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"observation not found: {observation_id}")
        return self._from_row(self._materialize_row(row))

    def mark(
        self,
        observation_id: str,
        status: str,
        *,
        reason: str = "observation processing completed",
        subject_id: str,
    ) -> ObservationRecord:
        if status not in {"analyzed", "rejected"}:
            raise ValueError("observation can only be marked analyzed or rejected")
        if not reason.strip() or len(reason) > 10_000:
            raise ValueError("observation status reason is invalid")
        with self.database.transaction() as connection:
            updated = connection.execute(
                "UPDATE observations SET status = ? WHERE observation_id = ? "
                "AND subject_id = ? AND status = 'new'",
                (status, observation_id, subject_id),
            )
            if updated.rowcount != 1:
                raise WorldStateConflictError("observation is missing or already finalized")
            now = utc_now()
            connection.execute(
                """INSERT INTO observation_status_transitions(
                    transition_id, observation_id, from_status, to_status,
                    reason, state_hash, created_at
                ) VALUES (?, ?, 'new', ?, ?, ?, ?)""",
                (
                    new_id("ostr"),
                    observation_id,
                    status,
                    reason,
                    self._transition_hash("new", status, reason),
                    now,
                ),
            )
            cancel_terminal_waits(
                connection, subject_id, f"world_cognition:{observation_id}", now=now
            )
            row = connection.execute(
                "SELECT * FROM observations WHERE observation_id = ? AND subject_id = ?",
                (observation_id, subject_id),
            ).fetchone()
            return self._from_row(self._materialize_row(row))

    def _materialize_row(
        self,
        row: Any,
        *,
        connection: Any | None = None,
        local_only: bool = False,
    ) -> dict[str, Any] | Any:
        archive_key = row["content_archive_key"]
        if archive_key is None:
            return row
        subject_id = str(row["subject_id"])
        if self._content_archive is None or self._content_archive_subject_id != subject_id:
            try:
                archive = ObservationContentArchive(
                    self.database,
                    self.database.path.parent / "subject" / "cold",
                    create_root=False,
                    subject_id=subject_id,
                )
            except (OSError, ValueError) as error:
                raise IntegrityError("observation archive key is unavailable or invalid") from error
            self._content_archive = archive
            self._content_archive_subject_id = subject_id
        assert self._content_archive is not None
        materialized = dict(row)
        materialized["content"] = self._content_archive.load_content(
            subject_id,
            str(archive_key),
            str(row["observation_id"]),
            connection=connection,
            local_only=local_only,
        )
        return materialized

    @staticmethod
    def _from_row(row: Any) -> ObservationRecord:
        if content_hash(row["content"]) != row["content_hash"]:
            raise IntegrityError(f"observation content hash mismatch: {row['observation_id']}")
        raw_signals = row["injection_signals_json"]
        if not isinstance(raw_signals, str):
            raise IntegrityError(f"observation signals invalid: {row['observation_id']}")
        try:
            signals = strict_json_loads(raw_signals)
        except (TypeError, ValueError) as error:
            raise IntegrityError(f"observation signals invalid: {row['observation_id']}") from error
        if not isinstance(signals, list) or not all(isinstance(item, str) for item in signals):
            raise IntegrityError(f"observation signals invalid: {row['observation_id']}")
        if ObservationStore._row_hash(row, tuple(signals)) != row["record_hash"]:
            raise IntegrityError(f"observation record hash mismatch: {row['observation_id']}")
        return ObservationRecord(
            row["observation_id"],
            row["subject_id"],
            row["source_id"],
            row["event_id"],
            row["canonical_url"],
            row["title"],
            row["content"],
            row["content_hash"],
            row["media_type"],
            tuple(signals),
            row["fetched_at"],
            row["status"],
        )

    @staticmethod
    def _record_hash(source_id: str, event_id: str, document: FetchedDocument) -> str:
        return content_hash(
            {
                "source_id": source_id,
                "event_id": event_id,
                "canonical_url": document.url,
                "title": document.title,
                "content_hash": document.content_hash,
                "media_type": document.media_type,
                "injection_signals": list(document.injection_signals),
                "etag": document.etag,
                "last_modified": document.last_modified,
                "fetched_at": document.fetched_at,
            }
        )

    @staticmethod
    def _row_hash(row: Any, signals: tuple[str, ...]) -> str:
        return content_hash(
            {
                "source_id": row["source_id"],
                "event_id": row["event_id"],
                "canonical_url": row["canonical_url"],
                "title": row["title"],
                "content_hash": row["content_hash"],
                "media_type": row["media_type"],
                "injection_signals": list(signals),
                "etag": row["http_etag"],
                "last_modified": row["http_last_modified"],
                "fetched_at": row["fetched_at"],
            }
        )

    @staticmethod
    def _transition_hash(from_status: str | None, to_status: str, reason: str) -> str:
        return content_hash({"from_status": from_status, "to_status": to_status, "reason": reason})


class WorldClaimStore:
    def __init__(self, database: Database):
        self.database = database
        self.causal = CausalStore(database)

    def create(
        self,
        subject_id: str,
        proposal: ClaimProposal,
        *,
        evidence_observation_ids: tuple[str, ...],
        reason: str = "claim inferred from observations",
        idempotency_key: str | None = None,
        evidence_assessments: tuple[ClaimEvidenceAssessment, ...] | None = None,
    ) -> ClaimRecord:
        with self.database.transaction() as connection:
            return self._create_connection(
                connection,
                subject_id,
                proposal,
                evidence_observation_ids=evidence_observation_ids,
                reason=reason,
                idempotency_key=idempotency_key,
                evidence_assessments=evidence_assessments,
            )

    def _create_connection(
        self,
        connection: sqlite3.Connection,
        subject_id: str,
        proposal: ClaimProposal,
        *,
        evidence_observation_ids: tuple[str, ...],
        reason: str = "claim inferred from observations",
        idempotency_key: str | None = None,
        evidence_assessments: tuple[ClaimEvidenceAssessment, ...] | None = None,
    ) -> ClaimRecord:
        if not reason.strip() or len(reason) > 10_000:
            raise ValueError("world claim reason is invalid")
        evidence = self._validate_evidence(connection, subject_id, evidence_observation_ids)
        assessments = self._normalize_assessments(
            evidence, evidence_assessments, default_stance="supports"
        )
        resolved_key = idempotency_key or content_hash(
            {"proposition": proposal.proposition, "evidence": list(evidence)}
        )
        if not resolved_key.strip() or len(resolved_key) > 256:
            raise ValueError("world claim idempotency key is invalid")
        existing = connection.execute(
            "SELECT * FROM world_claims WHERE subject_id = ? AND idempotency_key = ?",
            (subject_id, resolved_key),
        ).fetchone()
        if existing is not None:
            revision_row = connection.execute(
                "SELECT revision_id,evidence_observation_ids_json FROM world_claim_revisions "
                "WHERE claim_id=? AND revision_number=1",
                (existing["claim_id"],),
            ).fetchone()
            stored_ids = strict_json_loads(revision_row["evidence_observation_ids_json"])
            stored_rows = connection.execute(
                "SELECT observation_id,stance,basis,freshness,reason "
                "FROM world_claim_revision_evidence WHERE revision_id=?",
                (revision_row["revision_id"],),
            ).fetchall()
            stored_assessments = tuple(
                sorted(
                    (r["observation_id"], r["stance"], r["basis"], r["freshness"], r["reason"])
                    for r in stored_rows
                )
            )
            requested_assessments = tuple(
                sorted(
                    (a.observation_id, a.stance, a.basis, a.freshness, a.reason)
                    for a in assessments
                )
            )
            if (
                existing["proposition_hash"] != content_hash(proposal.proposition)
                or float(existing["confidence"]) != proposal.confidence
                or stored_ids != list(evidence)
                or (stored_rows and stored_assessments != requested_assessments)
                or (not stored_rows and evidence_assessments is not None)
            ):
                raise WorldStateConflictError(
                    "world claim idempotency key identifies different content or evidence"
                )
            return self._from_row(existing)
        claim_id = new_id("claim")
        now = utc_now()
        state_hash = self._state_hash(proposal.proposition, proposal.confidence, "active")
        connection.execute(
            """INSERT INTO world_claims(
                claim_id, subject_id, idempotency_key, proposition,
                proposition_hash, confidence,
                status, state_hash, current_revision, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, 1, ?, ?)""",
            (
                claim_id,
                subject_id,
                resolved_key,
                proposal.proposition,
                content_hash(proposal.proposition),
                proposal.confidence,
                state_hash,
                now,
                now,
            ),
        )
        revision_id = self._insert_revision(
            connection,
            claim_id,
            1,
            proposal.proposition,
            proposal.confidence,
            "active",
            evidence,
            reason,
            now,
        )
        self._insert_assessments(connection, subject_id, claim_id, revision_id, assessments, now)
        self._link_evidence(connection, subject_id, assessments, claim_id, proposal.confidence)
        return self._load_connection(connection, claim_id, subject_id=subject_id)

    def revise(
        self,
        claim_id: str,
        proposal: ClaimProposal,
        *,
        subject_id: str,
        status: str,
        evidence_observation_ids: tuple[str, ...],
        reason: str,
        expected_revision: int | None = None,
        evidence_assessments: tuple[ClaimEvidenceAssessment, ...] | None = None,
    ) -> ClaimRecord:
        with self.database.transaction() as connection:
            return self._revise_connection(
                connection,
                claim_id,
                proposal,
                subject_id=subject_id,
                status=status,
                evidence_observation_ids=evidence_observation_ids,
                reason=reason,
                expected_revision=expected_revision,
                evidence_assessments=evidence_assessments,
            )

    def _revise_connection(
        self,
        connection: Any,
        claim_id: str,
        proposal: ClaimProposal,
        *,
        stamp: str | None = None,
        subject_id: str,
        status: str,
        evidence_observation_ids: tuple[str, ...],
        reason: str,
        expected_revision: int | None = None,
        evidence_assessments: tuple[ClaimEvidenceAssessment, ...] | None = None,
    ) -> ClaimRecord:
        if status not in {"active", "contested", "retracted"}:
            raise ValueError(f"invalid world claim status: {status}")
        if not reason.strip() or len(reason) > 10_000:
            raise ValueError("world claim reason is invalid")
        row = self._get_row(connection, claim_id, subject_id=subject_id)
        revision = int(row["current_revision"])
        if expected_revision is not None and revision != expected_revision:
            raise WorldStateConflictError("world claim revision changed before update")
        evidence = self._validate_evidence(connection, row["subject_id"], evidence_observation_ids)
        default_stance = {
            "active": "supports",
            "contested": "counters",
            "retracted": "uncertain",
        }[status]
        assessments = self._normalize_assessments(
            evidence, evidence_assessments, default_stance=default_stance
        )
        revision += 1
        now = stamp or utc_now()
        state_hash = self._state_hash(proposal.proposition, proposal.confidence, status)
        revision_id = self._insert_revision(
            connection,
            claim_id,
            revision,
            proposal.proposition,
            proposal.confidence,
            status,
            evidence,
            reason,
            now,
        )
        connection.execute(
            """UPDATE world_claims SET proposition = ?, proposition_hash = ?,
                confidence = ?, status = ?, state_hash = ?, current_revision = ?,
                updated_at = ? WHERE claim_id = ? AND subject_id = ?""",
            (
                proposal.proposition,
                content_hash(proposal.proposition),
                proposal.confidence,
                status,
                state_hash,
                revision,
                now,
                claim_id,
                subject_id,
            ),
        )
        self._insert_assessments(
            connection, row["subject_id"], claim_id, revision_id, assessments, now
        )
        self._link_evidence(
            connection, row["subject_id"], assessments, claim_id, proposal.confidence
        )
        return self._load_connection(connection, claim_id, subject_id=subject_id)

    def get(self, claim_id: str, *, subject_id: str) -> ClaimRecord:
        with self.database.connection() as connection:
            return self._load_connection(connection, claim_id, subject_id=subject_id)

    @staticmethod
    def _validate_evidence(
        connection: Any, subject_id: str, observation_ids: tuple[str, ...]
    ) -> tuple[str, ...]:
        ids = tuple(dict.fromkeys(observation_ids))
        if not ids or len(ids) > 64:
            raise ValueError("world claim requires 1-64 observations")
        placeholders = ",".join("?" for _ in ids)
        rows = connection.execute(
            f"SELECT observation_id FROM observations WHERE subject_id = ? "
            f"AND observation_id IN ({placeholders})",
            (subject_id, *ids),
        ).fetchall()
        if {row["observation_id"] for row in rows} != set(ids):
            raise WorldStateConflictError("claim evidence is missing or belongs to another subject")
        return ids

    @staticmethod
    def _normalize_assessments(
        evidence: tuple[str, ...],
        assessments: tuple[ClaimEvidenceAssessment, ...] | None,
        *,
        default_stance: str,
    ) -> tuple[ClaimEvidenceAssessment, ...]:
        if assessments is None:
            return tuple(
                ClaimEvidenceAssessment(
                    observation_id=observation_id,
                    stance=default_stance,  # type: ignore[arg-type]
                    basis="unknown",
                    freshness="unknown",
                    reason=(
                        "Evidence stance follows the create/revise API contract; "
                        "directness and freshness were not assessed."
                    ),
                )
                for observation_id in evidence
            )
        if not 1 <= len(assessments) <= 64:
            raise ValueError("claim evidence assessments must contain 1-64 items")
        ids = tuple(item.observation_id for item in assessments)
        if len(set(ids)) != len(ids) or set(ids) != set(evidence):
            raise ValueError("claim evidence assessments must exactly match revision evidence")
        return assessments

    @staticmethod
    def _evidence_state_hash(
        subject_id: str,
        claim_id: str,
        revision_id: str,
        assessment: ClaimEvidenceAssessment,
    ) -> str:
        return content_hash(
            {
                "subject_id": subject_id,
                "claim_id": claim_id,
                "revision_id": revision_id,
                "observation_id": assessment.observation_id,
                "stance": assessment.stance,
                "basis": assessment.basis,
                "freshness": assessment.freshness,
                "reason": assessment.reason,
            }
        )

    @classmethod
    def _insert_assessments(
        cls,
        connection: Any,
        subject_id: str,
        claim_id: str,
        revision_id: str,
        assessments: tuple[ClaimEvidenceAssessment, ...],
        created_at: str,
    ) -> None:
        for assessment in assessments:
            connection.execute(
                """INSERT INTO world_claim_revision_evidence(
                    assessment_id,subject_id,claim_id,revision_id,observation_id,
                    stance,basis,freshness,reason,state_hash,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_id("ceva"),
                    subject_id,
                    claim_id,
                    revision_id,
                    assessment.observation_id,
                    assessment.stance,
                    assessment.basis,
                    assessment.freshness,
                    assessment.reason,
                    cls._evidence_state_hash(subject_id, claim_id, revision_id, assessment),
                    created_at,
                ),
            )

    def _link_evidence(
        self,
        connection: Any,
        subject_id: str,
        assessments: tuple[ClaimEvidenceAssessment, ...],
        claim_id: str,
        confidence: float,
    ) -> None:
        for item in assessments:
            relation, strength = {
                "supports": ("supports", confidence),
                "counters": ("contests", -confidence),
                "uncertain": ("uncertain", 0.0),
            }[item.stance]
            self.causal._add_connection(
                connection,
                subject_id,
                "observation",
                item.observation_id,
                relation,
                "world_claim",
                claim_id,
                strength=strength,
                metadata={"claim_evidence_stance": item.stance},
            )

    def evidence_history(
        self, claim_id: str, *, subject_id: str
    ) -> tuple[ClaimEvidenceRecord, ...]:
        """Return immutable assessments; legacy revisions remain explicitly unclassified."""
        with self.database.connection() as connection:
            self._get_row(connection, claim_id, subject_id=subject_id)
            revisions = connection.execute(
                "SELECT revision_id,revision_number,evidence_observation_ids_json,created_at "
                "FROM world_claim_revisions WHERE claim_id=? ORDER BY revision_number",
                (claim_id,),
            ).fetchall()
            result: list[ClaimEvidenceRecord] = []
            for revision in revisions:
                try:
                    raw_ids = strict_json_loads(revision["evidence_observation_ids_json"])
                except (TypeError, ValueError) as error:
                    raise IntegrityError(
                        f"invalid claim evidence list: {revision['revision_id']}"
                    ) from error
                if (
                    not isinstance(raw_ids, list)
                    or not raw_ids
                    or len(raw_ids) > 64
                    or not all(isinstance(value, str) and value for value in raw_ids)
                    or len(set(raw_ids)) != len(raw_ids)
                ):
                    raise IntegrityError(f"invalid claim evidence list: {revision['revision_id']}")
                rows = connection.execute(
                    """SELECT a.subject_id,a.observation_id,a.stance,a.basis,a.freshness,
                    a.reason,a.state_hash,o.source_id,s.url,o.content_hash,o.status,o.fetched_at
                    FROM world_claim_revision_evidence a
                    JOIN observations o ON o.observation_id=a.observation_id
                    JOIN world_sources s ON s.subject_id=o.subject_id AND s.source_id=o.source_id
                    WHERE a.claim_id=? AND a.revision_id=?
                    ORDER BY a.subject_id,a.observation_id""",
                    (claim_id, revision["revision_id"]),
                ).fetchall()
                if rows and (
                    any(row["subject_id"] != subject_id for row in rows)
                    or {row["observation_id"] for row in rows} != set(raw_ids)
                ):
                    raise IntegrityError(
                        f"claim evidence assessment set mismatch: {revision['revision_id']}"
                    )
                if not rows:
                    rows = []
                    for oid in raw_ids:
                        observation = connection.execute(
                            """SELECT o.source_id,s.url,o.content_hash,o.status,o.fetched_at
                            FROM observations o JOIN world_sources s
                              ON s.subject_id=o.subject_id AND s.source_id=o.source_id
                            WHERE o.subject_id=? AND o.observation_id=?""",
                            (subject_id, oid),
                        ).fetchone()
                        if observation is None:
                            raise IntegrityError(
                                f"legacy claim evidence observation is missing: {oid}"
                            )
                        rows.append(
                            {
                                "observation_id": oid,
                                "stance": "unclassified",
                                "basis": "unknown",
                                "freshness": "unknown",
                                "reason": (
                                    "Legacy revision predates per-observation evidence assessments."
                                ),
                                "state_hash": None,
                                "source_id": observation["source_id"],
                                "url": observation["url"],
                                "content_hash": observation["content_hash"],
                                "status": observation["status"],
                                "fetched_at": observation["fetched_at"],
                            }
                        )
                for row in rows:
                    if row["state_hash"] is not None:
                        assessment = ClaimEvidenceAssessment(
                            observation_id=row["observation_id"],
                            stance=row["stance"],
                            basis=row["basis"],
                            freshness=row["freshness"],
                            reason=row["reason"],
                        )
                        if (
                            self._evidence_state_hash(
                                subject_id, claim_id, revision["revision_id"], assessment
                            )
                            != row["state_hash"]
                        ):
                            raise IntegrityError(
                                "claim evidence assessment hash mismatch: "
                                f"{revision['revision_id']}"
                            )
                    result.append(
                        ClaimEvidenceRecord(
                            claim_id,
                            revision["revision_id"],
                            int(revision["revision_number"]),
                            row["observation_id"],
                            row["stance"],
                            row["basis"],
                            row["freshness"],
                            row["reason"],
                            row["source_id"] or "",
                            row["url"] or "",
                            row["content_hash"] or "",
                            row["status"] or "unknown",
                            row["fetched_at"],
                        )
                    )
            if not revisions:
                raise IntegrityError(f"world claim has no revisions: {claim_id}")
            return tuple(result)

    def evidence_summary(self, claim_id: str, *, subject_id: str) -> ClaimEvidenceSummary:
        claim = self.get(claim_id, subject_id=subject_id)
        current = tuple(
            item
            for item in self.evidence_history(claim_id, subject_id=subject_id)
            if item.revision_number == claim.current_revision
        )
        parents = list(range(len(current)))

        def root(index: int) -> int:
            while parents[index] != index:
                parents[index] = parents[parents[index]]
                index = parents[index]
            return index

        hosts = [url_host(item.canonical_url) for item in current]
        for left in range(len(current)):
            for right in range(left + 1, len(current)):
                if (
                    hosts[left] == hosts[right]
                    or current[left].content_hash == current[right].content_hash
                ):
                    a, b = root(left), root(right)
                    if a != b:
                        parents[b] = a
        groups = {root(index) for index in range(len(current))}
        by_hash: dict[str, list[str]] = {}
        for item in current:
            by_hash.setdefault(item.content_hash, []).append(item.observation_id)
        duplicates = tuple(
            tuple(ids) for digest, ids in sorted(by_hash.items()) if digest and len(ids) > 1
        )
        return ClaimEvidenceSummary(
            claim_id=claim_id,
            current_revision=claim.current_revision,
            evidence=current,
            independent_origin_count=len(groups),
            duplicate_content_groups=duplicates,
            stale_observation_ids=tuple(
                item.observation_id
                for item in current
                if item.freshness == "stale" or item.observation_status == "rejected"
            ),
            incomplete_assessment_observation_ids=tuple(
                item.observation_id
                for item in current
                if item.stance == "unclassified"
                or item.basis == "unknown"
                or item.freshness == "unknown"
            ),
        )

    @staticmethod
    def _state_hash(proposition: str, confidence: float, status: str) -> str:
        return content_hash(
            {
                "proposition": proposition,
                "confidence": float(confidence),
                "status": status,
            }
        )

    @classmethod
    def _insert_revision(
        cls,
        connection: Any,
        claim_id: str,
        revision: int,
        proposition: str,
        confidence: float,
        status: str,
        evidence: tuple[str, ...],
        reason: str,
        created_at: str,
    ) -> str:
        revision_id = new_id("crev")
        connection.execute(
            """INSERT INTO world_claim_revisions(
                revision_id, claim_id, revision_number, proposition, proposition_hash,
                confidence, status, evidence_observation_ids_json, reason,
                state_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                revision_id,
                claim_id,
                revision,
                proposition,
                content_hash(proposition),
                confidence,
                status,
                canonical_json(list(evidence)),
                reason,
                cls._state_hash(proposition, confidence, status),
                created_at,
            ),
        )
        return revision_id

    @staticmethod
    def _get_row(connection: Any, claim_id: str, *, subject_id: str) -> Any:
        row = connection.execute(
            "SELECT * FROM world_claims WHERE claim_id = ? AND subject_id = ?",
            (claim_id, subject_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"world claim not found: {claim_id}")
        return row

    @classmethod
    def _load_connection(cls, connection: Any, claim_id: str, *, subject_id: str) -> ClaimRecord:
        return cls._from_row(cls._get_row(connection, claim_id, subject_id=subject_id))

    @classmethod
    def _from_row(cls, row: Any) -> ClaimRecord:
        if content_hash(row["proposition"]) != row["proposition_hash"]:
            raise IntegrityError(f"world claim proposition hash mismatch: {row['claim_id']}")
        expected = cls._state_hash(row["proposition"], float(row["confidence"]), row["status"])
        if expected != row["state_hash"]:
            raise IntegrityError(f"world claim state hash mismatch: {row['claim_id']}")
        return ClaimRecord(
            row["claim_id"],
            row["subject_id"],
            row["proposition"],
            row["proposition_hash"],
            float(row["confidence"]),
            row["status"],
            row["state_hash"],
            int(row["current_revision"]),
            row["created_at"],
            row["updated_at"],
        )
