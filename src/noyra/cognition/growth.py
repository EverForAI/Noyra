"""Operator-only longitudinal measures. No prompts, URLs, claims or topic text leave here."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from noyra.core.errors import IntegrityError, KernelError
from noyra.core.types import content_hash, strict_json_loads
from noyra.world.store import ObservationStore, WorldClaimStore

from .discovery import host_key, topic_terms
from .topic_system import _state_hash


def settled_cost(row: sqlite3.Row) -> int | None:
    """Only settled, traceably priced attempts; an explicit free price is valid."""
    if (
        row["status"] not in ("succeeded", "failed")
        or row["attempt_status"] not in ("succeeded", "failed")
        or row["usage_source"] not in ("provider", "estimated")
        or strict_json_loads(row["pricing_snapshot_json"] or "{}").get("status")
        not in ("priced", "free")
    ):
        return None
    amount = row["cost_microusd"]
    return amount if isinstance(amount, int) and amount >= 0 else None


class GrowthWindow:
    """Two adjacent UTC cohorts on the observer's existing read transaction."""

    def __init__(self, db: sqlite3.Connection, subject: str, now: datetime, deadline: float):
        self.db = db
        self.subject = subject
        self.end = now.astimezone(UTC)
        self.mid = self.end - timedelta(days=30)
        self.start = self.mid - timedelta(days=30)
        self.deadline = deadline

    def check(self) -> None:
        if time.monotonic() >= self.deadline:
            raise TimeoutError

    def cohort(self, stamp: str) -> int | None:
        instant = datetime.fromisoformat(stamp)
        if instant.tzinfo is None:
            raise ValueError("ambiguous time")
        return int(instant >= self.mid) if self.start <= instant < self.end else None

    def rows(self, sql: str, limit: int) -> list[sqlite3.Row]:
        self.check()
        rows = self.db.execute(
            sql + " LIMIT :cap",
            dict(
                subject=self.subject,
                cap=limit + 1,
                start=self.start.isoformat(),
                end=self.end.isoformat(),
            ),
        ).fetchall()
        if len(rows) > limit:
            raise OverflowError
        return rows

    def coverage(self) -> dict[str, Any]:
        # Subject lifetime bounds possible coverage; retention may shorten it further.
        row = self.rows("SELECT created_at FROM subject_identity WHERE subject_id=:subject", 1)[0]
        origin = datetime.fromisoformat(row[0])
        if origin.tzinfo is None or origin > self.end:
            raise ValueError("ambiguous subject age")
        return dict(
            days=[
                max(0, (end - max(start, origin)).days)
                for start, end in ((self.start, self.mid), (self.mid, self.end))
            ]
        )

    def topics(self) -> dict[str, Any]:
        rows = self.rows(
            """SELECT * FROM research_topics WHERE subject_id=:subject
            ORDER BY updated_at DESC,topic_id""",
            512,
        )
        refs: list[dict[str, Any]] = []
        new = [0, 0]
        prior_terms: set[str] = set()
        current_terms: list[set[str]] = []
        states: Counter[str] = Counter()
        for r in rows:
            self.check()
            if _state_hash(dict(r)) != r["state_hash"]:
                raise IntegrityError("topic state mismatch")
            w = self.cohort(r["created_at"])
            if w is not None:
                new[w] += 1
                if r["source_count"] >= 2 and r["status"] != "withdrawn":
                    terms = topic_terms(r["normalized_question"])
                    if len(terms) >= 2:
                        if w == 0:
                            prior_terms.update(terms)
                        else:
                            current_terms.append(terms)
            states[r["status"]] += 1
            if len(refs) < 5 and r["status"] not in ("withdrawn", "completed", "evolving"):
                refs.append(
                    dict(
                        ref=content_hash([self.subject, r["topic_id"]])[:8],
                        state=r["status"],
                        observations=r["source_count"],
                        hypotheses=r["hypothesis_count"],
                    )
                )
        reasons: Counter[str] = Counter()
        for item in self.rows(
            """SELECT r.reason FROM research_topic_revisions r
            JOIN research_topics t ON r.topic_id=t.topic_id AND r.subject_id=t.subject_id
            AND t.current_revision=r.revision_number AND r.status=t.status
            WHERE t.subject_id=:subject AND t.status IN ('paused','deferred')""",
            512,
        ):
            reasons[
                {
                    "no fresh evidence after review": "idle",
                    "agenda retired: stale or withdrawn evidence": "stale",
                    "resolved without a qualifying comparison": "insufficient",
                    "linked goal status: paused": "goal",
                    "linked goal status: reconsidering": "goal",
                }.get(item[0], "other")
            ] += 1
        if sum(reasons.values()) != states["paused"] + states["deferred"]:
            raise IntegrityError("missing pause revision")
        links = [0, 0]
        for edge in self.rows(
            """SELECT created_at FROM research_topic_edges WHERE subject_id=:subject
            AND kind='related'
            AND julianday(created_at) BETWEEN julianday(:start) AND julianday(:end)""",
            512,
        ):
            w = self.cohort(edge[0])
            if w is not None:
                links[w] += 1
        return dict(
            new_directions=sum(t.isdisjoint(prior_terms) for t in current_terms)
            if prior_terms
            else None,
            links=links,
            new=new,
            active=states["active"],
            gathering=states["gathering"],
            candidates=states["candidate"],
            paused=states["paused"],
            deferred=states["deferred"],
            reasons=dict(reasons),
            recent=refs,
        )

    def pipeline(self) -> dict[str, Any]:
        """Different denominator from the two calendar windows: recent logical calls."""
        from .output_window import output_window

        sample = output_window(self.db, self.subject, checkpoint=self.check)
        fields = (
            "calls",
            "dispatched_calls",
            "succeeded",
            "failed",
            "invalid_structure",
            "unknown",
            "committed",
            "effect",
            "rejected",
            "unverified",
        )
        return dict(
            limit=100,
            families={
                family: {key: counts.get(key, 0) for key in fields}
                for family, counts in sample.items()
                if family != "other"
            },
            other_calls=sample.get("other", {}).get("calls", 0),
        )

    def exploration(self) -> dict[str, Any]:
        from .exploration_trace import _verified_run
        from .output_window import _outcome

        seen: set[str] = set()
        queries: list[set[str]] = [set(), set()]
        leads = [0, 0]
        missing = [0, 0]
        fetched: list[set[str]] = [set(), set()]
        analyzed: list[set[str]] = [set(), set()]
        linked: list[set[str]] = [set(), set()]
        recent: list[str] = []
        for outcome in self.rows(
            """SELECT * FROM metacognitive_outcomes WHERE subject_id=:subject
            AND strategy='research' AND source_type='research_run'
            AND julianday(created_at) BETWEEN julianday(:start) AND julianday(:end)
            ORDER BY julianday(created_at) DESC, rowid DESC""",
            64,
        ):
            self.check()
            w = self.cohort(outcome["created_at"])
            if w is None:
                continue
            _, run, readings = _verified_run(self.db, self.subject, outcome, seen)
            if run["status"] not in ("accepted", "no_results", "failed") or not run["goal_id"]:
                continue
            queries[w].add(run["query_hash"])
            leads[w] += run["result_count"]
            missing[w] += int(readings is None)
            for reading in readings or []:
                self.check()
                obs = self.db.execute(
                    "SELECT status,injection_signals_json,content_hash FROM observations "
                    "WHERE subject_id=? AND observation_id=?",
                    (self.subject, reading["observation_id"]),
                ).fetchone()
                if not obs or obs[2] != reading["content_hash"]:
                    raise IntegrityError("unbound reading")
                if obs[1] != "[]":
                    continue
                fetched[w].add(obs[2])
                if obs[0] != "analyzed":
                    continue
                analyzed[w].add(obs[2])
                oid = reading["observation_id"]
                calls = self.db.execute(
                    "SELECT call_id FROM model_calls WHERE subject_id=? "
                    "AND purpose=? AND status='succeeded' LIMIT 2",
                    (self.subject, "world_cognition:" + oid),
                ).fetchall()
                if (
                    len(calls) == 1
                    and _outcome(self.db, self.subject, "world", oid, calls[0][0]) == "effect"
                ):
                    linked[w].add(obs[2])
            ref = content_hash([self.subject, run["query_hash"]])[:8]
            if w and len(recent) < 5 and ref not in recent:
                recent.append(ref)
        return dict(
            queries=list(map(len, queries)),
            recent=recent,
            leads=leads,
            missing=missing,
            fetched=list(map(len, fetched)),
            analyzed=list(map(len, analyzed)),
            with_claims=list(map(len, linked)),
        )

    def reading(self) -> dict[str, Any]:
        hosts: list[Counter[str]] = [Counter(), Counter()]
        distinct: list[set[str]] = [set(), set()]
        rows = self.rows(
            """SELECT o.source_id,o.event_id,o.canonical_url,o.title,o.content_hash,
            o.media_type,o.http_etag,o.http_last_modified,o.fetched_at,o.record_hash
            FROM observations o JOIN events e ON e.subject_id=o.subject_id AND e.event_id=o.event_id
            WHERE o.subject_id=:subject AND o.status='analyzed' AND o.injection_signals_json='[]'
            AND e.source='safe_web_reader' AND e.event_type='world_observation'
            AND julianday(o.fetched_at) BETWEEN julianday(:start) AND julianday(:end)""",
            2048,
        )
        for r in rows:
            self.check()
            w = self.cohort(r["fetched_at"])
            if w is None:
                continue
            host = host_key(r["canonical_url"])
            if not host or ObservationStore._row_hash(r, ()) != r["record_hash"]:
                raise IntegrityError("reading metadata mismatch")
            hosts[w][host] += 1
            distinct[w].add(r["content_hash"])
        return dict(
            reads=[sum(h.values()) for h in hosts],
            distinct=list(map(len, distinct)),
            hosts=list(map(len, hosts)),
            new_hosts=len(hosts[1].keys() - hosts[0].keys()),
            largest=[max(h.values(), default=0) for h in hosts],
        )

    def corrections(self) -> dict[str, Any]:
        changed = [0, 0]
        contested = [0, 0]
        retracted = [0, 0]
        for r in self.rows(
            """SELECT r.*,p.proposition_hash AS old_hash,p.status AS old_status,
            p.proposition AS old_text,p.confidence AS old_confidence,p.state_hash AS old_state
            FROM world_claim_revisions r JOIN world_claims c ON c.claim_id=r.claim_id
            LEFT JOIN world_claim_revisions p ON p.claim_id=r.claim_id
            AND p.revision_number=r.revision_number-1
            WHERE c.subject_id=:subject AND r.revision_number>1
            AND julianday(r.created_at) BETWEEN julianday(:start) AND julianday(:end)""",
            512,
        ):
            self.check()
            w = self.cohort(r["created_at"])
            if w is None:
                continue
            if (
                not r["old_hash"]
                or content_hash(r["old_text"]) != r["old_hash"]
                or WorldClaimStore._state_hash(r["old_text"], r["old_confidence"], r["old_status"])
                != r["old_state"]
                or content_hash(r["proposition"]) != r["proposition_hash"]
                or WorldClaimStore._state_hash(r["proposition"], r["confidence"], r["status"])
                != r["state_hash"]
            ):
                raise IntegrityError("revision mismatch")
            changed[w] += int(r["old_hash"] != r["proposition_hash"])
            contested[w] += int(r["status"] == "contested" and r["old_status"] != "contested")
            retracted[w] += int(r["status"] == "retracted" and r["old_status"] != "retracted")
        return dict(changed=changed, contested=contested, retracted=retracted)

    def interests(self) -> dict[str, Any]:
        from .motivation import MotivationDevelopment
        from .research import AutonomousResearch
        from .research_behavior import interest_behavior_since_review

        counts = {
            k: [0, 0]
            for k in (
                "sustain",
                "reconsider",
                "release",
                "uncertain",
                "with_search",
                "with_reading",
                "unattributed",
            )
        }
        boundaries: dict[str, str] = {}
        trajectories = 0
        reviews = self.rows(
            """SELECT * FROM motivation_reviews WHERE subject_id=:subject
            AND status IN ('committed','no_change') AND proposal_json LIKE '%interest_trajectories%'
            AND julianday(created_at) BETWEEN julianday(:start) AND julianday(:end)
            ORDER BY julianday(created_at) DESC,rowid DESC""",
            64,
        )
        # SQLite may collapse several microsecond values into one millisecond.
        for r in sorted(
            reviews, key=lambda x: datetime.fromisoformat(x["created_at"]), reverse=True
        ):
            self.check()
            w = self.cohort(r["created_at"])
            if w is None:
                continue
            proposal = strict_json_loads(r["proposal_json"])
            if proposal["interest_trajectories"]:
                MotivationDevelopment.verify_review_call(self.db, self.subject, r)
                for t in proposal["interest_trajectories"]:
                    self.check()
                    trajectories += 1
                    if trajectories > 64:
                        raise OverflowError
                    counts[t["disposition"]][w] += 1
                    topic = t["topic_id"]
                    behavior = interest_behavior_since_review(
                        self.db,
                        self.subject,
                        topic,
                        r["created_at"],
                        AutonomousResearch.verified_readings,
                        observed_until=boundaries.get(topic, self.end.isoformat()),
                    )
                    boundaries[topic] = r["created_at"]
                    if (
                        behavior["research_run_sample_truncated"]
                        or behavior.get("unverified_run_count")
                        or "integrity_verified_run_count" not in behavior
                    ):
                        counts["unattributed"][w] += 1
                    else:
                        counts["with_search"][w] += int(
                            behavior["integrity_verified_run_count"] > 0
                        )
                        counts["with_reading"][w] += int(behavior["verified_reading_count"] > 0)
        return counts

    def results(self) -> dict[str, Any]:
        from .research_report import ResearchReportStore

        reviews: list[set[str]] = [set(), set()]
        deliveries: list[set[str]] = [set(), set()]
        for r in self.rows(
            """SELECT v.subject_id,v.topic_id,v.report_id,v.report_hash,v.topic_revision,v.status,
            CASE WHEN length(CAST(v.report_json AS BLOB))<=262144
            THEN v.report_json END report_json,
            d.acceptance_json,d.acceptance_hash,d.criteria_hash,
            d.created_at AS accepted_at,d.topic_id AS delivered_topic
            FROM research_report_versions v LEFT JOIN research_report_deliveries d
            ON d.report_id=v.report_id AND d.subject_id=v.subject_id
            WHERE v.subject_id=:subject AND v.status='reviewed' AND
            (julianday(v.created_at) BETWEEN julianday(:start) AND julianday(:end)
            OR julianday(d.created_at) BETWEEN julianday(:start) AND julianday(:end))""",
            64,
        ):
            self.check()
            if r["report_json"] is None:
                raise OverflowError
            report = ResearchReportStore.read_version(r, self.subject)
            if not report["history"]:
                raise IntegrityError("missing report history")
            for review in report["history"]:
                w = self.cohort(review["reviewed_at"])
                if w is not None:
                    reviews[w].add(review["call_id"])
            if r["accepted_at"]:
                if r["delivered_topic"] != r["topic_id"]:
                    raise IntegrityError("delivery topic mismatch")
                ResearchReportStore.checked_receipt(r, report)
                w = self.cohort(r["accepted_at"])
                if w is not None:
                    deliveries[w].add(r["report_id"])
        return dict(comparisons=list(map(len, reviews)), deliveries=list(map(len, deliveries)))

    def efficiency(self) -> dict[str, Any]:
        # Cohort by call creation, including failed retries in the numerator.
        from .output_window import _outcome

        verified: list[set[str]] = [set(), set()]
        unverified = [0, 0]
        costs = [0, 0]
        missing = [0, 0]
        estimated: list[set[str]] = [set(), set()]
        outputs: list[set[str]] = [set(), set()]
        calls: list[set[str]] = [set(), set()]
        for r in self.rows(
            """SELECT c.call_id,c.created_at,c.usage_estimated,c.status,substr(c.purpose,17) AS oid,
            a.status AS attempt_status,a.usage_source,a.pricing_snapshot_json,
            a.cost_microusd,o.content_hash FROM model_calls c
            LEFT JOIN model_attempts a ON a.call_id=c.call_id AND a.subject_id=c.subject_id
            LEFT JOIN observations o ON o.observation_id=substr(c.purpose,17)
            AND o.subject_id=c.subject_id AND o.status='analyzed' AND o.injection_signals_json='[]'
            WHERE c.subject_id=:subject AND c.purpose GLOB 'world_cognition:*'
            AND julianday(c.created_at) BETWEEN julianday(:start) AND julianday(:end)""",
            2048,
        ):
            self.check()
            w = self.cohort(r["created_at"])
            if w is None:
                continue
            first = r["call_id"] not in calls[w]
            calls[w].add(r["call_id"])
            if r["attempt_status"] != "cancelled":
                if r["usage_estimated"] or r["usage_source"] == "estimated":
                    estimated[w].add(r["call_id"])
                amount = settled_cost(r)
                missing[w] += int(amount is None)
                costs[w] += amount or 0
            if first and r["status"] == "succeeded":
                outcome = _outcome(self.db, self.subject, "world", r["oid"], r["call_id"])
                unverified[w] += int(outcome == "unverified")
                if r["content_hash"]:
                    outputs[w].add(r["content_hash"])
                    if outcome == "effect":
                        verified[w].add(r["content_hash"])
        return dict(
            calls=list(map(len, calls)),
            cost=costs,
            missing=missing,
            estimated=list(map(len, estimated)),
            outputs=list(map(len, outputs)),
            verified=list(map(len, verified)),
            unverified=unverified,
        )


def growth_snapshot(
    db: sqlite3.Connection, subject: str, now: datetime, deadline: float
) -> dict[str, Any]:
    window = GrowthWindow(db, subject, now, deadline)
    result: dict[str, Any] = {"format": "growth/v1", "as_of": window.end.isoformat()}
    for measure in (
        window.coverage,
        window.topics,
        window.reading,
        window.corrections,
        window.results,
        window.interests,
        window.efficiency,
        window.exploration,
        window.pipeline,
    ):
        key = measure.__name__
        try:
            window.check()
            data = measure()
            window.check()
            result[key] = dict(status="ok", **data)
        except OverflowError:
            result[key] = {"status": "limited"}
        except (
            sqlite3.Error,
            TimeoutError,
            KernelError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            RecursionError,
        ):
            result[key] = {"status": "unavailable"}
    return result
