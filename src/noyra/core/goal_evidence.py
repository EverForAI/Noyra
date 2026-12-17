"""Disposable, bounded replay of append-only review receipts. No database writes."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .types import canonical_json, content_hash, strict_json_loads

if TYPE_CHECKING:
    from .goal_contract import Definition

PAGE = 64
MAX_LINKS = 65536


def instant(text: str) -> datetime:
    if not isinstance(text, str) or len(text) > 64:
        raise ValueError("invalid evidence time")
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("ambiguous evidence time")
    return value.astimezone(UTC)


def _changes(row: sqlite3.Row) -> list[dict[str, Any]]:
    proposal = strict_json_loads(row["body"])
    if not isinstance(proposal, dict) or content_hash(proposal) != row["proposal_hash"]:
        raise ValueError("invalid proposal")
    changes = proposal["belief_revisions"]
    if (
        not isinstance(changes, list)
        or len(changes) > 8
        or not all(isinstance(r, dict) for r in changes)
    ):
        raise ValueError("invalid revisions")
    beliefs = [r["belief_id"] for r in changes]
    if not all(isinstance(i, str) and i for i in beliefs) or len(set(beliefs)) != len(beliefs):
        raise ValueError("invalid belief ids")
    state = {
        "model_call_id": row["model_call_id"],
        "status": row["status"],
        "trigger_observation_id": row["trigger_observation_id"],
        "belief_ids": beliefs,
        "prediction_ids": strict_json_loads(row["resolved_prediction_ids_json"]),
        "summary": row["summary"],
    }
    if (
        content_hash(state) != row["state_hash"]
        or canonical_json(beliefs) != row["applied_belief_ids_json"]
    ):
        raise ValueError("unapplied revisions")
    return changes


@dataclass(frozen=True)
class Receipt:
    at: datetime
    sequence: int


@dataclass
class ReviewHistory:
    # Key by exact observation AND belief. Later support never erases a past
    # objection. A separate rule can recognize fresh independent corroboration.
    support: dict[str, dict[str, Receipt]] = field(default_factory=dict)
    counter: dict[str, dict[str, Receipt]] = field(default_factory=dict)
    # First citation in any committed review, even for a different belief.
    # Later reviews cannot turn already-known material into fresh evidence.
    first_citation: dict[str, int] = field(default_factory=dict)
    definitions: dict[str, Definition] = field(default_factory=dict)
    cursor: int = 0
    links: int = 0
    complete: bool = False
    _anchor: tuple[Any, ...] | None = None
    _owned: int = 0
    _subject: str | None = None

    def advance(self, c: sqlite3.Connection, subject: str, deadline: float) -> None:
        # Only an accelerator: after restart/replacement rebuild from durable
        # metadata. Use insertion order, not wall time, for backdated commits.
        if self._subject != subject:
            self.reset()
        if (
            self.cursor
            and not c.execute(
                "SELECT 1 FROM epistemic_review_runs WHERE rowid=?", (self.cursor,)
            ).fetchone()
        ):
            self.reset()
        if self._owned:
            anchor = c.execute(
                "SELECT review_id,state_hash,proposal_hash FROM epistemic_review_runs "
                "WHERE rowid=? AND subject_id=?",
                (self._owned, subject),
            ).fetchone()
            if anchor is None or tuple(anchor) != self._anchor:
                self.reset()
        self._subject = subject
        self.complete = False
        # Bound physical rows too, including when another subject has a large tail.
        stop = c.execute(
            "SELECT max(seq) FROM (SELECT rowid AS seq FROM epistemic_review_runs "
            "WHERE rowid>? ORDER BY rowid LIMIT ?)",
            (self.cursor, PAGE + 1),
        ).fetchone()[0]
        if stop is None:
            self.complete = True
            return
        rows = c.execute(
            """SELECT rowid AS seq,review_id,created_at,status,proposal_hash,
              model_call_id,trigger_observation_id,state_hash,
              CASE WHEN length(CAST(applied_belief_ids_json AS BLOB))<=4096
                   THEN applied_belief_ids_json END AS applied_belief_ids_json,
              CASE WHEN length(CAST(resolved_prediction_ids_json AS BLOB))<=4096
                   THEN resolved_prediction_ids_json END AS resolved_prediction_ids_json,
              CASE WHEN length(CAST(summary AS BLOB))<=80000 THEN summary END AS summary,
              CASE WHEN length(CAST(proposal_json AS BLOB))<=65536 THEN proposal_json END AS body
           FROM epistemic_review_runs NOT INDEXED WHERE rowid>? AND rowid<=? AND subject_id=?
           ORDER BY rowid LIMIT ?""",
            (self.cursor, stop, subject, PAGE + 1),
        ).fetchall()
        for row in rows[:PAGE]:
            if time.monotonic() >= deadline:
                raise TimeoutError
            if row["status"] == "committed":
                self._apply(row)
            elif row["status"] not in {"no_change", "rejected"}:
                raise ValueError("invalid review status")
            self.cursor = self._owned = row["seq"]
            self._anchor = (row["review_id"], row["state_hash"], row["proposal_hash"])
        if len(rows) <= PAGE:
            # Do not retain metadata from a foreign subject. The physical cursor
            # can move past unrelated rows while the last owned anchor remains.
            self.cursor = stop
            self.complete = (
                c.execute(
                    "SELECT 1 FROM epistemic_review_runs WHERE rowid>? LIMIT 1", (stop,)
                ).fetchone()
                is None
            )

    def reset(self) -> None:
        self.definitions.clear()
        self.support.clear()
        self.counter.clear()
        self.first_citation.clear()
        self._owned = self.cursor = self.links = 0
        self._anchor = None
        self.complete = False

    def _apply(self, row: sqlite3.Row) -> None:
        changes = _changes(row)
        if not changes:
            return
        at = instant(row["created_at"])
        pending = []
        for change in changes:
            belief = change["belief_id"]
            if len(belief) > 256:
                raise ValueError("invalid belief id")
            for name, target in (
                ("supporting_observation_ids", self.support),
                ("counter_observation_ids", self.counter),
            ):
                ids = change[name]
                if (
                    not isinstance(ids, list)
                    or len(ids) > 16
                    or not all(isinstance(i, str) and 0 < len(i) <= 256 for i in ids)
                ):
                    raise ValueError("invalid observation ids")
                for oid in set(ids):
                    pending.append((target, oid, belief))
        # Validate a whole review before advancing its high water mark.
        new_links = sum(belief not in target.get(oid, {}) for target, oid, belief in pending)
        if self.links + new_links > MAX_LINKS:
            raise ValueError("review reference capacity reached")
        self.links += new_links
        for target, oid, belief in pending:
            self.first_citation.setdefault(oid, row["seq"])
            by_belief = target.setdefault(oid, {})
            # A backdated objection must also supersede earlier support in
            # commit order. Keep both high water marks for objections only.
            previous = by_belief.get(belief)
            stamp = max(previous.at, at) if previous and target is self.counter else at
            by_belief[belief] = Receipt(stamp, row["seq"])
