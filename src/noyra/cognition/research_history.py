"""Explicit operator drill-down; never part of the cached runtime summary."""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import suppress
from datetime import datetime
from typing import Any

from noyra.core.database import Database
from noyra.core.errors import IntegrityError, NotFoundError
from noyra.core.types import content_hash, strict_json_loads
from noyra.world.store import WorldClaimStore

from . import inquiry, topic_evidence
from .discovery import topic_terms
from .growth import settled_cost
from .research import topic_interest
from .research_report import ResearchReportStore, _ReceiptReview
from .research_topics import LocalReadings
from .topic_system import _state_hash
from .work_usage import CognitiveWorkUsageProjection


def _ref(subject: str, topic: str) -> str:
    return content_hash([subject, topic])[:16]


class _PageCosts:
    """Read-only, single-subject lookups shared by at most eight versions."""

    def __init__(self, db: sqlite3.Connection, subject: str):
        self.db = db
        self.subject = subject
        self.usage = CognitiveWorkUsageProjection(db, subject)
        self.plans: dict[str, dict[str, Any] | None] = {}
        self.readings: dict[tuple[str, str], list[sqlite3.Row]] = {}
        self.attempts: dict[str, list[tuple[int | None, bool, bool]]] = {}

    def plan(self, run: str) -> dict[str, Any] | None:
        if run not in self.plans:
            rows = self.db.execute(
                """SELECT decision_id FROM metacognitive_outcomes WHERE subject_id=?
                AND strategy='research' AND source_type='research_run' AND source_id=? LIMIT 2""",
                (self.subject, run),
            ).fetchall()
            work = self.usage.for_decision(rows[0][0]) if len(rows) == 1 else None
            # Discard per-call token breakdowns and roles once attributed. The
            # page needs only IDs and the run-level completeness indicators.
            if work and work.get("research_id") == run:
                self.plans[run] = {**work, "calls": tuple(c["call_id"] for c in work["calls"])}
            else:
                self.plans[run] = None
        return self.plans[run]

    def reading(self, observation: str, cutoff: str) -> list[sqlite3.Row]:
        key = (observation, cutoff)
        if key not in self.readings:
            self.readings[key] = self.db.execute(
                """SELECT call_id,status FROM model_calls WHERE subject_id=? AND purpose=?
                AND julianday(created_at)<=julianday(?) LIMIT 17""",
                (self.subject, "world_cognition:" + observation, cutoff),
            ).fetchall()
        return self.readings[key]

    def charges(self, cid: str) -> list[tuple[int | None, bool, bool]]:
        if cid not in self.attempts:
            rows = self.db.execute(
                """SELECT c.status,a.status AS attempt_status,a.cost_microusd,a.usage_source,
                a.pricing_snapshot_json,c.usage_estimated FROM model_calls c JOIN model_attempts a
                ON a.subject_id=c.subject_id AND a.call_id=c.call_id WHERE c.subject_id=?
                AND c.call_id=? AND a.status!='cancelled' LIMIT 33""",
                (self.subject, cid),
            ).fetchall()
            # Retain derived amounts, never raw pricing snapshots. Oversized
            # groups are unknown, not the sum of the first 32 attempts.
            settled = ("succeeded", "failed")
            self.attempts[cid] = [
                (
                    settled_cost(row) if len(rows) <= 32 else None,
                    row["status"] in settled and row["attempt_status"] in settled,
                    bool(row["usage_source"] == "estimated" or row["usage_estimated"]),
                )
                for row in rows
            ]
        return self.attempts[cid]


def _cost(db: sqlite3.Connection, subject: str, report: dict[str, Any]) -> dict[str, Any]:
    return _version_cost(_PageCosts(db, subject), report)


def _version_cost(page: _PageCosts, report: dict[str, Any]) -> dict[str, Any]:
    """Deduplicate within this version only. Shared inputs are not marginal costs."""
    calls: dict[str, str] = {}
    gaps = set()
    coverage = report.get("search_coverage")
    issues: set[str] = set()
    if coverage is None:
        if report.get("goals") or report["search_history"]:
            issues.add("legacy_window")
    elif (
        not isinstance(coverage, dict)
        or type(coverage.get("older")) is not bool
        or type(coverage.get("omitted")) is not int
        or not 0 <= coverage["omitted"] <= 8
        or len(report["search_history"]) + coverage["omitted"] > 8
        or (coverage["older"] and len(report["search_history"]) + coverage["omitted"] != 8)
    ):
        raise IntegrityError("invalid plan coverage")
    else:
        if coverage["older"]:
            issues.add("older_plans")
        if coverage["omitted"]:
            issues.add("oversize")
    if issues:
        gaps.add("search")
    for plan in report["search_history"]:
        work = page.plan(plan["run"])
        if not work or work["actual_goal_id"] not in report["goals"]:
            gaps.add("search")
            issues.add("unmapped")
            continue
        if not work["cost_complete"]:
            gaps.add("search")
            if work.get("external_search_actions") or work.get("external_search_provider_uses"):
                issues.add("external")
            if work.get("ambiguous_auxiliary_call_keys"):
                issues.add("unmapped")
            if work.get("unsettled_attempts"):
                issues.add("unsettled")
            if work.get("unknown_price_attempts") or work.get("unknown_cost_legacy_calls"):
                issues.add("unpriced")
        for call_id in work["calls"]:
            calls[call_id] = "search"
    for source in report["sources"].values():
        matches = page.reading(source["observation_id"], report["history"][-1]["reviewed_at"])
        if not matches or len(matches) > 16:
            issues.add("oversize" if matches else "unmapped")
            gaps.add("reading")
            continue
        if not any(row[1] == "succeeded" for row in matches):
            issues.add("unmapped")
            gaps.add("reading")
        for row in matches:
            calls[row[0]] = "reading"
    for review in report["history"]:
        calls[review["call_id"]] = "review"
    costs = dict(search=0, reading=0, review=0)
    estimated = attempts = 0
    if len(calls) > 128:
        raise OverflowError
    for cid, stage in calls.items():
        charges = page.charges(cid)
        if not charges or len(charges) > 32:
            issues.add("oversize" if charges else "unmapped")
            gaps.add(stage)
            continue
        for amount, settled, estimate in charges:
            attempts += 1
            if amount is None:
                issues.add("unpriced" if settled else "unsettled")
                gaps.add(stage)
                continue
            costs[stage] += amount
            if estimate:
                estimated += 1
    return dict(
        calls=len(calls),
        attempts=attempts,
        known_microusd=costs,
        estimated=estimated,
        missing=sorted(gaps),
        issues=sorted(issues),
        scope="version_shared_inputs",
        lifetime_microusd=None,
        total_microusd=None if gaps else sum(costs.values()),
    )


def _connections(
    db: sqlite3.Connection,
    subject: str,
    agenda: str,
    question: str,
    current: dict[str, Any] | None,
    cold: LocalReadings | None = None,
) -> list[dict[str, Any]]:
    if not current:
        return []
    evidence = inquiry.materials(db, subject, agenda, cold)
    origins = {k for item in evidence.values() for k in item["origins"]}
    terms = topic_terms(question)
    concepts = {term for item in evidence.values() for term in topic_terms(item["proposition"])}
    result = []
    for related in inquiry.related_materials(db, subject, agenda, cold):
        claims = related["claims"]
        if not all(c["revision_id"] in current.get("related_revisions", []) for c in claims):
            continue
        other = topic_terms(related["question"])
        shared_terms = concepts.intersection(
            term for c in claims for term in topic_terms(c["proposition"])
        )
        overlap = any(origins.intersection(c["origins"]) for c in claims)
        result.append(
            dict(
                question=related["question"],
                claims=len(claims),
                shared_origin=overlap,
                shared_terms=len(shared_terms),
                direction_hint=not overlap
                and min(len(terms), len(other)) >= 2
                and terms.isdisjoint(other)
                and len(shared_terms) >= 2
                and not current["repeated_origin_signal"]
                and not current["shared_origin_signal"],
            )
        )
    return result


def _reports(
    db: sqlite3.Connection, subject: str, tid: str, before: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    anchor = None
    if before:
        matches = db.execute(
            """SELECT rowid FROM research_report_versions
            WHERE subject_id=? AND topic_id=? AND history_ref(report_id)=? LIMIT 2""",
            (subject, tid, before),
        ).fetchall()
        if len(matches) != 1:
            raise NotFoundError("invalid report position")
        anchor = matches[0][0]
    result: list[dict[str, Any]] = []
    page = _PageCosts(db, subject)
    # Seek on the topic/rowid index; the lookahead row never loads a report.
    boundary = " AND rowid<?" if anchor is not None else ""
    params = (subject, tid, anchor) if anchor is not None else (subject, tid)
    ids = db.execute(
        "SELECT rowid FROM research_report_versions WHERE subject_id=? AND topic_id=?"
        + boundary
        + " ORDER BY rowid DESC LIMIT 9",
        params,
    ).fetchall()
    if not ids:
        return [], None
    last = None
    slots = ",".join("?" for _ in ids[:8])
    for row in db.execute(
        f"""SELECT subject_id,topic_id,topic_revision,status,report_id,report_hash,
        created_at,CASE WHEN length(CAST(report_json AS BLOB))<=262144
        THEN report_json END report_json FROM research_report_versions NOT INDEXED
        WHERE rowid IN ({slots}) AND subject_id=? AND topic_id=? ORDER BY rowid DESC""",
        (*(r[0] for r in ids[:8]), subject, tid),
    ):
        last = _ref(subject, row["report_id"])
        if row["report_json"] is None:
            raise OverflowError
        batch = _ReceiptReview.from_version(row, subject)
        report = batch.report
        # Seek by report rather than scanning the subject's date index.
        receipt = db.execute(
            """SELECT * FROM research_report_deliveries WHERE +subject_id=?
            AND report_id=? ORDER BY rowid LIMIT 1""",
            (subject, row["report_id"]),
        ).fetchone()
        cost = None
        if receipt:
            ResearchReportStore._checked_receipt(receipt, batch)
            # A missing billing link cannot revoke a validated historical receipt.
            with suppress(
                ValueError, TypeError, AttributeError, LookupError, IntegrityError, OverflowError
            ):
                cost = _version_cost(page, report)
        # An optional projection must not hide the history or relax receipt checks.
        quality = None
        with suppress(IntegrityError):
            grade = batch.grade()
            # Different notebook cycles may reuse slot letters, and a model can
            # reorder findings. Bind private labels to this version, not to the
            # current review or its array order. Never edit the verified receipt.
            statements = (
                {f["slot"]: f["statement"] for f in report.get("current_findings", [])}
                if grade["findings"]
                else {}
            )
            quality = {
                **grade,
                "findings": [
                    {**f, "statement": statements[f["slot"]][:240]} for f in grade["findings"]
                ],
            }
        result.append(
            dict(
                at=row["created_at"],
                state=row["status"],
                revision=row["topic_revision"],
                accepted_at=receipt["created_at"] if receipt else None,
                cost=cost,
                evidence_review=quality,
            )
        )
    return result, last if len(ids) > 8 else None


def _evidence(db: sqlite3.Connection, subject: str, review: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for event, revision in review["revisions"].items():
        r = db.execute(
            """SELECT r.*,c.current_revision,c.status AS head_status,o.observation_id
            FROM world_claim_revisions r JOIN world_claims c ON c.claim_id=r.claim_id
            JOIN observations o ON o.subject_id=c.subject_id AND o.event_id=?
            WHERE c.subject_id=? AND r.revision_id=?""",
            (event, subject, revision),
        ).fetchone()
        if (
            not r
            or strict_json_loads(r["evidence_observation_ids_json"]) != [r["observation_id"]]
            or content_hash(r["proposition"]) != r["proposition_hash"]
            or WorldClaimStore._state_hash(r["proposition"], r["confidence"], r["status"])
            != r["state_hash"]
        ):
            raise IntegrityError("invalid historical claim")
        result.append(
            dict(
                statement=r["proposition"][:320],
                superseded=r["current_revision"] != r["revision_number"]
                or r["head_status"] != "active",
            )
        )
    return result


def _detail(
    db: sqlite3.Connection,
    subject: str,
    topic: sqlite3.Row,
    cold: LocalReadings,
    before_revision: int | None,
    before_report: str | None,
) -> dict[str, Any]:
    tid = topic["topic_id"]
    timeline: list[dict[str, Any]] = []
    if before_revision is not None and not 1 < before_revision <= topic["current_revision"]:
        raise NotFoundError("invalid revision position")
    expected = topic["current_revision"] if before_revision is None else before_revision - 1
    page_size = min(32, expected)
    for r in db.execute(
        """SELECT * FROM research_topic_revisions WHERE subject_id=?
        AND topic_id=? AND revision_number<=? ORDER BY revision_number DESC LIMIT 32""",
        (subject, tid, expected),
    ):
        if (
            r["revision_number"] != expected
            or _state_hash({**dict(topic), **dict(r), "current_revision": expected})
            != r["state_hash"]
            or (expected == topic["current_revision"] and r["state_hash"] != topic["state_hash"])
        ):
            raise IntegrityError("invalid topic history")
        timeline.append(
            dict(at=r["created_at"], revision=expected, state=r["status"], reason=r["reason"][:240])
        )
        expected -= 1
    if len(timeline) != page_size:
        raise IntegrityError("missing revisions")
    agenda = topic_evidence.latest_agenda(db, subject, tid)
    reviews = []
    connections = []
    if agenda:
        current = topic_evidence.current_review(db, subject, agenda[0], cold)
        connections = _connections(db, subject, agenda[0], topic["question"], current, cold)
        previous: dict[str, str] = {}
        for review in inquiry.history(db, subject, agenda[0]):
            findings = []
            for h in review["hypotheses"]:
                slot = h["slot"]
                findings.append(
                    dict(
                        slot=slot,
                        statement=h["statement"][:320],
                        falsifier=h["falsifier"][:320],
                        before=previous.get(slot, "untested"),
                        after=review["states"][slot],
                        evidence=[
                            {e["event_id"]: e["relation"] for e in h["evidence"]}[event]
                            for event in review["revisions"]
                        ],
                    )
                )
            previous = review["states"]
            reviews.append(
                dict(
                    at=review["created_at"],
                    findings=findings,
                    evidence=_evidence(db, subject, review),
                    current=bool(
                        current
                        and current["call"] == review["call"]
                        and topic["status"] != "withdrawn"
                    ),
                    next_question=(review["next_question"] or "")[:320],
                )
            )
    parent = db.execute(
        """SELECT t.question FROM research_topic_edges e
        JOIN research_topics t ON t.topic_id=e.source_id AND t.subject_id=e.subject_id
        WHERE e.subject_id=? AND e.target_id=? AND e.kind='related'
        AND e.reason='review follow-up' LIMIT 1""",
        (subject, tid),
    ).fetchone()
    reports, next_report = _reports(db, subject, tid, before_report)
    interest = topic_interest(db, subject, tid)
    return dict(
        interest=dict(
            at=interest["reviewed_at"],
            disposition=interest["disposition"],
            interpretation=interest["interpretation"][:400],
            reconsider_if=interest["what_would_change"][:320],
        )
        if interest
        else None,
        created_at=topic["created_at"],
        parent_question=parent[0][:320] if parent else None,
        question=topic["question"],
        timeline=timeline,
        older_revisions=expected,
        reviews=reviews,
        connections=connections,
        reports=reports,
        next_report=next_report,
        next_revision=expected + 1 if expected else None,
    )


def _resolve(db: sqlite3.Connection, subject: str, refs: set[str]) -> dict[str, sqlite3.Row]:
    # A detail request on a later page has two short references. Resolve both
    # in one subject scan and reject collisions anywhere, not just on the page.
    if not refs:
        return {}
    slots = ",".join("?" for _ in refs)
    matches = db.execute(
        f"""SELECT * FROM research_topics WHERE subject_id=?
        AND history_ref(topic_id) IN ({slots}) LIMIT 3""",
        (subject, *refs),
    ).fetchall()
    resolved = {_ref(subject, row["topic_id"]): row for row in matches}
    if len(matches) != len(refs) or resolved.keys() != refs:
        raise NotFoundError("invalid topic reference")
    for row in matches:
        if _state_hash(dict(row)) != row["state_hash"]:
            raise IntegrityError("invalid topic")
    return resolved


def research_history(
    database: Database,
    subject: str,
    ref: str | None = None,
    *,
    cursor: str | None = None,
    before_revision: int | None = None,
    before_report: str | None = None,
) -> dict[str, Any]:
    if (ref is None and (before_report is not None or before_revision is not None)) or any(
        v is not None and not re.fullmatch("[0-9a-f]{16}", v) for v in (ref, before_report)
    ):
        raise NotFoundError("invalid history position")
    deadline = time.monotonic() + 1.0
    with database.read_transaction() as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA busy_timeout=100")  # Lock waits do not invoke the progress handler.
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
        db.create_function("history_ref", 1, lambda key: _ref(subject, key), deterministic=True)
        stamp = cursor_ref = None
        if cursor is not None:
            if not re.fullmatch(r"(?:[0-9a-f]{2}){1,48}\.[0-9a-f]{16}", cursor):
                raise NotFoundError("invalid history position")
            raw, cursor_ref = cursor.split(".")
            try:
                stamp = bytes.fromhex(raw).decode("ascii")
                if datetime.fromisoformat(stamp).tzinfo is None:
                    raise ValueError
            except ValueError as error:
                raise NotFoundError("invalid history timestamp") from error
        resolved = _resolve(db, subject, {r for r in (cursor_ref, ref) if r is not None})
        # Use the original sort timestamp even if the anchor was updated.
        anchor = resolved[cursor_ref]["topic_id"] if cursor_ref is not None else None
        boundary = (
            " AND updated_at<=:stamp AND (updated_at<:stamp OR topic_id>:anchor)"
            if stamp is not None
            else ""
        )
        rows = db.execute(
            "SELECT * FROM research_topics WHERE subject_id=:subject"
            + boundary
            + " ORDER BY updated_at DESC,topic_id LIMIT 25",
            dict(subject=subject, stamp=stamp, anchor=anchor),
        ).fetchall()
        items = []
        for row in rows[:24]:
            if _state_hash(dict(row)) != row["state_hash"]:
                raise IntegrityError("invalid topic")
            key = _ref(subject, row["topic_id"])
            items.append(dict(ref=key, question=row["question"][:160], state=row["status"]))
        next_cursor = (
            rows[23]["updated_at"].encode("ascii").hex() + "." + items[-1]["ref"]
            if len(rows) > 24
            else None
        )
        detail = (
            _detail(
                db,
                subject,
                resolved[ref],
                LocalReadings(database, subject),
                before_revision,
                before_report,
            )
            if ref is not None
            else None
        )
        if time.monotonic() >= deadline:
            raise TimeoutError
        return dict(
            format="research-history/v1",
            items=items,
            truncated=len(rows) > 24,
            next_cursor=next_cursor,
            detail=detail,
        )
