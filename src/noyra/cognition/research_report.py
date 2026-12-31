"""Private, reproducible research reports over a bounded inquiry cycle."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from noyra.core.database import Database
from noyra.core.errors import ArchiveUnavailableError, IntegrityError
from noyra.core.types import canonical_json, content_hash, new_id, strict_json_loads, utc_now
from noyra.world.store import ObservationStore, WorldClaimStore
from noyra.world.types import ClaimEvidenceAssessment, ClaimProposal

from . import inquiry, research_quality, research_topics, topic_evidence, topic_policy
from .settings import CognitionSettings

# Notebook evidence only; never satisfies a project-specific contract.
_NOTEBOOK_CRITERIA = ("noyra-check/v1:distinct-content:2",)
_LOCAL_FAILURES = (ArchiveUnavailableError, topic_evidence.PlanBindingError)
_SCAN_LIMIT = 16
_OUTPUT_LIMIT = 4


def _citation(
    db: Any,
    store: ObservationStore,
    subject: str,
    event: str,
    revision: str,
    digest: str,
    *,
    local_only: bool,
    traces: dict[str, research_quality.Trace] | None = None,
) -> dict[str, Any]:
    row = db.execute(
        """SELECT o.*, s.status AS source_status FROM observations o
        JOIN world_sources s ON s.subject_id=o.subject_id AND s.source_id=o.source_id
        JOIN events e ON e.subject_id=o.subject_id AND e.event_id=o.event_id
        WHERE o.subject_id=? AND o.event_id=? AND e.event_type='world_observation'
        AND e.source='safe_web_reader' AND o.content_hash=?""",
        (subject, event, digest),
    ).fetchone()
    if row is None:
        raise IntegrityError("missing report observation")
    obs = store._from_row(store._materialize_row(row, connection=db, local_only=local_only))
    r = db.execute(
        """SELECT r.* FROM world_claim_revisions r JOIN world_claims c ON c.claim_id=r.claim_id
        WHERE c.subject_id=? AND r.revision_id=?""",
        (subject, revision),
    ).fetchone()
    if (
        r is None
        or r["status"] != "active"
        or obs.injection_signals
        or strict_json_loads(r["evidence_observation_ids_json"]) != [obs.observation_id]
        or content_hash(r["proposition"]) != r["proposition_hash"]
        or WorldClaimStore._state_hash(r["proposition"], r["confidence"], r["status"])
        != r["state_hash"]
    ):
        raise IntegrityError("invalid report citation binding")
    claim = WorldClaimStore._load_connection(db, r["claim_id"], subject_id=subject)
    current = db.execute(
        "SELECT revision_id,state_hash FROM world_claim_revisions "
        "WHERE claim_id=? AND revision_number=?",
        (claim.claim_id, claim.current_revision),
    ).fetchone()
    if (
        current is None
        or current[1] != claim.state_hash
        or claim.current_revision < r["revision_number"]
    ):
        raise IntegrityError("inconsistent report claim head")
    assessment = db.execute(
        "SELECT * FROM world_claim_revision_evidence WHERE revision_id=? AND observation_id=?",
        (revision, obs.observation_id),
    ).fetchone()
    stance, basis, freshness = "unclassified", "unknown", "unknown"
    if assessment is not None:
        item = ClaimEvidenceAssessment.model_validate(
            {k: assessment[k] for k in ("observation_id", "stance", "basis", "freshness", "reason")}
        )
        if (
            assessment["subject_id"] != subject
            or assessment["claim_id"] != claim.claim_id
            or assessment["state_hash"]
            != WorldClaimStore._evidence_state_hash(subject, claim.claim_id, revision, item)
        ):
            raise IntegrityError("invalid report evidence assessment")
        stance, basis, freshness = item.stance, item.basis, item.freshness
    issues = []
    if current[0] != revision:
        issues.append("superseded")
    if claim.status != "active":
        issues.append(claim.status)
    if freshness == "stale":
        issues.append("stale")
    if obs.status != "analyzed" or row["source_status"] not in ("candidate", "active"):
        issues.append("reading_ineligible")
    if traces is not None:
        traces[event] = research_quality.trace(obs.canonical_url, obs.content)
    return dict(
        event_id=event,
        observation_id=obs.observation_id,
        source_id=obs.source_id,
        url=obs.canonical_url,
        fetched_at=obs.fetched_at,
        content_hash=digest,
        excerpt=obs.content[:480],
        excerpt_truncated=len(obs.content) > 480,
        claim_id=claim.claim_id,
        revision_id=revision,
        proposition=r["proposition"],
        claim_assessment=dict(stance=stance, basis=basis, freshness=freshness),
        latest_revision_id=current[0],
        latest_status=claim.status,
        issues=issues,
    )


def contest_exact_claim(
    database: Database,
    db: Any,
    subject: str,
    agenda: str,
    call: str,
    proposal: inquiry.InquiryProposal,
    comparison: dict[str, Any],
    stamp: str,
) -> None:
    """Only after adjudication, in the same transaction as the bound thought.

    An interpretation of two observations can raise a dispute, never rewrite
    the original proposition, change confidence or declare a fact false.
    """
    if (
        proposal.goal_candidate is not None
        or comparison["shared_origin_signal"]
        or comparison["repeated_origin_signal"]
        or comparison.get("related_origin_signal")
    ):
        return
    claims = {c["event_id"]: c for c in comparison["claims"]}
    matches = []
    for hypothesis in proposal.hypotheses:
        support = [e for e in hypothesis.evidence if e.relation == "support"]
        counter = [e for e in hypothesis.evidence if e.relation == "counter"]
        if (
            support
            and counter
            and hypothesis.statement == claims[support[0].event_id]["proposition"]
        ):
            matches.append((hypothesis, support[0], counter[0]))
    if len(matches) != 1:
        return
    h, original, rival = matches[0]
    pair = research_topics._receipts(db, agenda)[0]
    hashes = dict(zip(pair["events"], pair["hashes"], strict=True))
    store = ObservationStore(database)
    left, right = [
        _citation(
            db, store, subject, e.event_id, e.revision_id, hashes[e.event_id], local_only=False
        )
        for e in (original, rival)
    ]
    if any(c["issues"] or c["claim_assessment"]["stance"] != "supports" for c in (left, right)):
        return
    claim = WorldClaimStore._load_connection(db, left["claim_id"], subject_id=subject)
    if claim.proposition != h.statement or claim.status != "active":
        return
    reason = f"Inquiry {call} slot {h.slot}: {h.rationale}"
    WorldClaimStore(database)._revise_connection(
        db,
        claim.claim_id,
        ClaimProposal(proposition=claim.proposition, confidence=claim.confidence),
        subject_id=subject,
        status="contested",
        expected_revision=claim.current_revision,
        evidence_observation_ids=(left["observation_id"], right["observation_id"]),
        reason=reason,
        stamp=stamp,
        evidence_assessments=(
            ClaimEvidenceAssessment(
                observation_id=left["observation_id"],
                **left["claim_assessment"],
                reason="Retain the original supporting observation.",
            ),
            ClaimEvidenceAssessment(
                observation_id=right["observation_id"],
                stance="counters",
                basis="indirect",
                freshness=right["claim_assessment"]["freshness"],
                reason=reason,
            ),
        ),
    )


def build_report(
    database: Database,
    db: Any,
    subject: str,
    topic: Any,
    dossier: dict[str, Any],
    *,
    local_only: bool = False,
) -> dict[str, Any]:
    """Derive the report and every citation from one read snapshot, never a model summary."""
    from .research import topic_interest

    agenda = dossier["agenda_id"]
    reviews = inquiry.history(db, subject, agenda) if agenda else []
    pairs = research_topics._receipts(db, agenda) if reviews else []
    store = ObservationStore(database)
    sources: dict[str, dict[str, Any]] = {}
    traces: dict[str, research_quality.Trace] = {}
    timeline: list[dict[str, Any]] = []
    previous: dict[str, str] = {}
    for review in reviews:
        matches = [p for p in pairs if sorted(p["events"]) == review["events"]]
        if len(matches) != 1:
            raise IntegrityError("report comparison lacks a unique reading pair")
        pair = matches[0]
        for event, digest in zip(pair["events"], pair["hashes"], strict=True):
            if event in sources:
                raise IntegrityError("report reuses a reading across epochs")
            sources[event] = _citation(
                db,
                store,
                subject,
                event,
                review["revisions"][event],
                digest,
                local_only=local_only,
                traces=traces,
            )
        findings = []
        for h in review["hypotheses"]:
            slot = h["slot"]
            state = review["states"][slot]
            findings.append(
                dict(
                    slot=slot,
                    statement=h["statement"],
                    state=state,
                    previous_state=previous.get(slot),
                    falsifier=h["falsifier"],
                    model_rationale=h["rationale"],
                    citations=h["evidence"],
                )
            )
        timeline.append(
            dict(
                reviewed_at=review["created_at"],
                call_id=review["call"],
                shared_origin=review["shared_origin_signal"],
                repeated_origin=review["repeated_origin_signal"],
                related_origin=review.get("related_origin_signal", False),
                findings=findings,
                next_question=review["next_question"],
            )
        )
        previous = review["states"]
    invalidated = [event for event, citation in sources.items() if citation["issues"]]
    if topic["status"] == "withdrawn":
        status = "withdrawn"
    elif not timeline:
        status = "awaiting_comparison"
    elif invalidated or not dossier["current_review"]:
        status = "requires_reassessment"
    else:
        status = "reviewed"
    current = timeline[-1]["findings"] if status == "reviewed" else []
    body = dict(
        format="noyra-research-report/v1",
        topic_id=topic["topic_id"],
        topic_revision=topic["current_revision"],
        topic_status=topic["status"],
        question=topic["question"],
        agenda_id=agenda,
        scope="latest_inquiry_cycle",
        background=dossier["origin_notes"],
        interest_context=topic_interest(db, subject, topic["topic_id"]),
        goals=dossier["goals"],
        method="Compare hypotheses against paired observations and pinned claim revisions.",
        search_history=dossier["recent_plans"],
        status=status,
        sources=sources,
        history=timeline,
        current_findings=current,
        invalidated_events=invalidated,
        uncertainties=dict(
            freshness_unknown=[
                e for e, s in sources.items() if s["claim_assessment"]["freshness"] == "unknown"
            ],
            non_supporting_claims=[
                e for e, s in sources.items() if s["claim_assessment"]["stance"] != "supports"
            ],
            origin_overlap=any(
                t["shared_origin"] or t["repeated_origin"] or t["related_origin"] for t in timeline
            ),
        ),
        evidence_needed="Reassess changed evidence before reusing any finding."
        if status == "requires_reassessment"
        else dossier["evidence_needed"],
        follow_on_topics=dossier["follow_on_topics"],
        limitations="Hypothesis relations are judgments, not proof of truth or publisher "
        "independence. Search history and reflections are context only.",
    )
    if dossier.get("search_coverage") is not None:
        body["search_coverage"] = dossier["search_coverage"]
    if traces:
        body["origin_screen"] = research_quality.screen(traces)
    body["text"] = _render(body)
    return {**body, "report_hash": content_hash(body)}


def _render(report: dict[str, Any]) -> str:
    """Plain text for private inspection. Keep model language distinct from observations."""

    def line(value: str) -> str:
        return " ".join(value.split())

    states = {
        "untested": "尚未证实",
        "provisional": "暂获支持",
        "contested": "存在争议",
        "weakened": "支持减弱",
        "withdrawn": "已撤回",
    }
    relations = {"support": "支持", "counter": "反对", "uncertain": "不确定", "unrelated": "无关"}
    status = {
        "reviewed": "已完成阶段比较\uff0c不代表结论已证实",
        "withdrawn": "课题已撤回\uff0c仅供追溯",
        "awaiting_comparison": "暂无可复核的比较",
        "requires_reassessment": "证据或上下文已变化\uff0c原判断待复核",
    }
    lines = [
        "研究问题\uff1a" + line(report["question"]),
        "状态\uff1a" + status[report["status"]],
        "方法\uff1a逐轮对照两条观测与当时的知识版本。支持和反对关系来自模型判断\uff0c不代表事实认证。",
    ]
    for note in report["background"]:
        lines.append("背景\uff08内部反思\uff09\uff1a" + line(note["reflection"]))
    interest = report["interest_context"]
    if interest and interest["interpretation"]:
        lines.append(
            "\u5174\u8da3\u53d8\u5316(\u5185\u90e8\u89e3\u91ca): "
            + line(interest["interpretation"])
        )
    refs = {event: f"[{i}]" for i, event in enumerate(report["sources"], 1)}
    for index, review in enumerate(report["history"], 1):
        lines.append(f"第 {index} 轮 · {review['reviewed_at']}\uff08历史记录\uff09")
        for finding in review["findings"]:
            before = finding["previous_state"]
            change = (states[before] + " → " if before else "") + states[finding["state"]]
            citations = "、".join(
                relations[c["relation"]] + refs[c["event_id"]] for c in finding["citations"]
            )
            lines.extend(
                [
                    f"{finding['slot']}\uff1a{line(finding['statement'])}\uff08{change}\uff1b{citations}\uff09",
                    "  判断依据\uff08模型解释\uff09\uff1a" + line(finding["model_rationale"]),
                    "  反证条件\uff1a" + line(finding["falsifier"]),
                ]
            )
        if review["next_question"]:
            lines.append("当时提出的后续问题\uff1a" + line(review["next_question"]))
    if report["current_findings"]:
        lines.append(
            "本轮判断\uff1a"
            + "\uff1b".join(f"{f['slot']} {states[f['state']]}" for f in report["current_findings"])
        )
    else:
        lines.append("当前无可沿用的阶段判断。")
    if report["uncertainties"]["origin_overlap"]:
        lines.append("存在同源或重复来源信号\uff0c不能据此认定独立印证。")
    for event, source in report["sources"].items():
        label = refs[event] + ("\uff08需复核\uff09" if source["issues"] else "")
        lines.extend(
            [
                f"{label} {line(source['url'])} · {source['fetched_at']}",
                "  当时的知识判断\uff1a" + line(source["proposition"]),
                "  观测摘录\uff1a"
                + line(source["excerpt"])
                + ("…" if source["excerpt_truncated"] else ""),
            ]
        )
    return "\n".join(lines)


def compare_reports(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Compare usable judgments only. Suspension is not a substantive retraction."""
    if old["topic_id"] != new["topic_id"]:
        raise IntegrityError("report comparison crosses topics")
    a, b = old["sources"], new["sources"]
    left, right = ({f["slot"]: f for f in r["current_findings"]} for r in (old, new))
    shared = sorted(left.keys() & right.keys())
    changes = []
    for key in shared:
        before, after = left[key], right[key]
        if before == after:
            continue
        state = after["state"]
        kind = (
            "replaced"
            if before["statement"] != after["statement"]
            else (
                "revised"
                if before["state"] == state
                else {
                    "provisional": "strengthened",
                    "weakened": "weakened",
                    "withdrawn": "withdrawn",
                }.get(state, "changed")
            )
        )
        changes.append(
            dict(
                slot=key,
                kind=kind,
                before=before["state"],
                after=state,
                previous_citations=before["citations"],
                citations=after["citations"],
            )
        )

    def questions(r: dict[str, Any]) -> set[str]:
        return {h["next_question"] for h in r["history"] if h["next_question"]}

    body = dict(
        format="noyra-research-report-diff/v1",
        topic_id=new["topic_id"],
        from_report_hash=old["report_hash"],
        to_report_hash=new["report_hash"],
        status_change=[old["status"], new["status"]],
        sources=dict(
            added=sorted(b.keys() - a.keys()),
            removed=sorted(a.keys() - b.keys()),
            changed=[e for e in sorted(a.keys() & b.keys()) if a[e] != b[e]],
            invalidated={
                e: b[e]["issues"]
                for e in sorted(b)
                if b[e]["issues"] and not a.get(e, {}).get("issues")
            },
            restored=sorted(
                e for e in a.keys() & b.keys() if a[e]["issues"] and not b[e]["issues"]
            ),
        ),
        findings=dict(
            added=sorted(right.keys() - left.keys()),
            removed=sorted(left.keys() - right.keys()),
            changes=changes,
            suspended=sorted(left) if new["status"] == "requires_reassessment" else [],
        ),
        uncertainties={
            k: [old["uncertainties"][k], v]
            for k, v in new["uncertainties"].items()
            if old["uncertainties"][k] != v
        },
        new_questions=sorted(questions(new) - questions(old)),
        new_follow_on_topics=sorted(set(new["follow_on_topics"]) - set(old["follow_on_topics"])),
    )
    return {**body, "diff_hash": content_hash(body)}


class _ReceiptReview:
    """One frozen version, never shared across versions or read transactions."""

    def __init__(self, report: dict[str, Any]):
        self.report = report
        self._grade: dict[str, Any] | None = None
        self._verified = False

    @classmethod
    def from_version(cls, row: Any, subject: str) -> _ReceiptReview:
        batch = cls(ResearchReportStore.read_version(row, subject))
        # A stored body containing an envelope field is not the same hash
        # domain as the v2 delivery input. Preserve the independent check.
        batch._verified = "report_id" not in batch.report
        return batch

    def grade(self) -> dict[str, Any]:
        if self._grade is None:
            # Never accept a caller-supplied score or hash the delivery envelope.
            if not self._verified:
                ResearchReportStore._body(
                    {k: v for k, v in self.report.items() if k != "report_id"}
                )
            self._grade = research_quality.assess(self.report)
        return self._grade


class ResearchReportStore:
    """Append-only report versions and explicit, non-dispatching re-assessment work."""

    def __init__(self, database: Database, subject_id: str):
        self.database = database
        self.subject_id = subject_id

    @staticmethod
    def _body(report: dict[str, Any]) -> dict[str, Any]:
        body = dict(report)
        report_hash = body.pop("report_hash", None)
        if not isinstance(report_hash, str) or content_hash(body) != report_hash:
            raise IntegrityError("research report hash mismatch")
        return body

    @classmethod
    def _matches(cls, saved: dict[str, Any], live: dict[str, Any]) -> bool:
        """Current v1 evidence, not identity of two immutable artifacts.

        Only the planner log is ambient. Keep the exact hashed snapshot of that log
        and compare every other field (including rendered text and source states).
        Both inputs must originate from a verified version or a live rebuild.
        """
        if saved["report_hash"] == live["report_hash"]:
            return True
        if saved["format"] != "noyra-research-report/v1" or live["format"] != saved["format"]:
            return False
        body = cls._body(live)
        # A pre-screen version retains its original evidence scope. A new
        # screen can never be retrofitted to, or used to promote, that version.
        if "origin_screen" not in saved:
            body.pop("origin_screen", None)
        body["search_history"] = saved["search_history"]
        # Coverage belongs to the frozen search log, not to the judgment.
        body.pop("search_coverage", None)
        if "search_coverage" in saved:
            body["search_coverage"] = saved["search_coverage"]
        if "restored_after" in saved:
            body["restored_after"] = saved["restored_after"]
        return bool(content_hash(body) == saved["report_hash"])

    def _read(self, row: Any) -> dict[str, Any]:
        report = self.read_version(row, self.subject_id)
        if "restored_after" in report and (
            not row["supersedes_report_id"]
            or report["restored_after"] != row["supersedes_report_id"]
        ):
            raise IntegrityError("invalid report restoration binding")
        return report

    @classmethod
    def read_version(cls, row: Any, subject_id: str) -> dict[str, Any]:
        if not row or row["subject_id"] != subject_id:
            raise IntegrityError("report unavailable")
        report = strict_json_loads(row["report_json"])
        if (
            not isinstance(report, dict)
            or report.get("format") != "noyra-research-report/v1"
            or any(
                report.get(k) != row[k]
                for k in ("report_hash", "topic_id", "topic_revision", "status")
            )
        ):
            raise IntegrityError("inconsistent report version")
        cls._body(report)
        return report

    def _head(self, db: Any, topic_id: str) -> Any:
        return db.execute(
            "SELECT * FROM research_report_versions WHERE subject_id=? AND topic_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (self.subject_id, topic_id),
        ).fetchone()

    def _live(
        self, db: Any, topic: Any, settings: CognitionSettings, *, local_only: bool = True
    ) -> dict[str, Any]:
        dossier = topic_evidence.dossier(
            db,
            self.subject_id,
            topic,
            settings,
            research_topics.LocalReadings(self.database, self.subject_id),
        )
        return build_report(
            self.database, db, self.subject_id, topic, dossier, local_only=local_only
        )

    def snapshot(
        self, topic_id: str, settings: CognitionSettings, *, now: str | None = None
    ) -> dict[str, Any]:
        from .topic_system import ResearchTopicStore

        with self.database.transaction() as db:
            topic = ResearchTopicStore(self.database, self.subject_id)._get(db, topic_id)
            return self._save(
                db, self._live(db, topic, settings, local_only=False), now or utc_now()
            )

    def _save(self, db: Any, report: dict[str, Any], stamp: str) -> dict[str, Any]:
        topic_id = report["topic_id"]
        previous = self._head(db, topic_id)
        if previous and self._matches(self._read(previous), report):
            return dict(previous)
        existing = db.execute(
            "SELECT * FROM research_report_versions WHERE subject_id=? AND topic_id=? "
            "AND report_hash=?",
            (self.subject_id, topic_id, report["report_hash"]),
        ).fetchone()
        if existing:
            # A -> B -> A is a new transition, never a pointer back to an old
            # delivery, decision or follow-up. Bind this occurrence to B.
            self._read(existing)
            body = self._body(report)
            body["restored_after"] = previous["report_id"]
            report = {**body, "report_hash": content_hash(body)}
        rid = new_id("rreport")
        db.execute(
            "INSERT INTO research_report_versions VALUES(?,?,?,?,?,?,?,?,?)",
            (
                rid,
                self.subject_id,
                topic_id,
                report["topic_revision"],
                report["report_hash"],
                canonical_json(report),
                report["status"],
                previous["report_id"] if previous else None,
                stamp,
            ),
        )
        if previous:
            diff = compare_reports(self._read(previous), report)
            db.execute(
                "INSERT INTO research_report_diffs VALUES(?,?,?,?,?,?,?,?)",
                (
                    new_id("rdiff"),
                    self.subject_id,
                    topic_id,
                    previous["report_id"],
                    rid,
                    diff["diff_hash"],
                    canonical_json(diff),
                    stamp,
                ),
            )
        if report["status"] == "requires_reassessment":
            db.execute(
                "INSERT INTO research_report_reassessments VALUES(?,?,?,?,?,'pending',?,NULL)",
                (new_id("rrequest"), self.subject_id, topic_id, rid, REASON, stamp),
            )
        return dict(self._head(db, topic_id))

    def versions(self, topic_id: str) -> list[dict[str, Any]]:
        with self.database.read_transaction() as db:
            rows = db.execute(
                "SELECT * FROM research_report_versions WHERE subject_id=? AND topic_id=? "
                "ORDER BY rowid",
                (self.subject_id, topic_id),
            ).fetchall()
            for row in rows:
                self._read(row)
            return [dict(r) for r in rows]

    def load(self, report_id: str) -> dict[str, Any]:
        with self.database.read_transaction() as db:
            return self._read(
                db.execute(
                    "SELECT * FROM research_report_versions WHERE subject_id=? AND report_id=?",
                    (self.subject_id, report_id),
                ).fetchone()
            )

    def _diff(self, db: Any, row: Any) -> dict[str, Any] | None:
        parent = row["supersedes_report_id"]
        if not parent:
            return None
        old = db.execute(
            "SELECT * FROM research_report_versions WHERE report_id=?", (parent,)
        ).fetchone()
        expected = compare_reports(self._read(old), self._read(row))
        stored = db.execute(
            "SELECT * FROM research_report_diffs WHERE to_report_id=?", (row["report_id"],)
        ).fetchall()
        # Legacy v135 pairs have no materialized comparison.
        if stored and (
            len(stored) != 1
            or stored[0]["subject_id"] != self.subject_id
            or stored[0]["topic_id"] != row["topic_id"]
            or stored[0]["from_report_id"] != parent
            or stored[0]["diff_hash"] != expected["diff_hash"]
            or stored[0]["diff_json"] != canonical_json(expected)
        ):
            raise IntegrityError("invalid report comparison")
        return dict(from_report_id=parent, to_report_id=row["report_id"], diff=expected)

    def diffs(self, topic_id: str) -> list[dict[str, Any]]:
        with self.database.read_transaction() as db:
            return [
                d
                for r in db.execute(
                    "SELECT * FROM research_report_versions WHERE subject_id=? AND topic_id=? "
                    "ORDER BY rowid",
                    (self.subject_id, topic_id),
                )
                if (d := self._diff(db, r))
            ]

    def pending_reassessments(self, *, topic_id: str | None = None) -> list[dict[str, Any]]:
        with self.database.read_transaction() as connection:
            if topic_id is None:
                rows = connection.execute(
                    "SELECT * FROM research_report_reassessments "
                    "WHERE subject_id=? AND status='pending' "
                    "ORDER BY created_at,request_id",
                    (self.subject_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM research_report_reassessments WHERE subject_id=? AND topic_id=? "
                    "AND status='pending' ORDER BY created_at,request_id",
                    (self.subject_id, topic_id),
                ).fetchall()
            return [dict(self._request(connection, row["request_id"])[0]) for row in rows]

    def _request(self, db: Any, rid: str) -> tuple[Any, dict[str, Any], Any]:
        q = db.execute(
            "SELECT * FROM research_report_reassessments WHERE subject_id=? AND request_id=?",
            (self.subject_id, rid),
        ).fetchone()
        if not q or q["reason"] != REASON:
            raise IntegrityError("unavailable reassessment")
        row = db.execute(
            "SELECT * FROM research_report_versions WHERE report_id=?", (q["report_id"],)
        ).fetchone()
        report = self._read(row)
        if (
            report["topic_id"] != q["topic_id"]
            or report["status"] != "requires_reassessment"
            or row["created_at"] != q["created_at"]
        ):
            raise IntegrityError("invalid reassessment binding")
        self._diff(db, row)
        last = db.execute(
            "SELECT * FROM research_report_decisions WHERE request_id=? ORDER BY "
            "sequence DESC LIMIT 1",
            (rid,),
        ).fetchone()
        if last:
            payload = dict(last)
            payload.pop("sequence")
            digest = payload.pop("decision_hash")
            ctx = strict_json_loads(last["context_json"])
            deferred = last["decision"] == "defer"
            if (
                content_hash(payload) != digest
                or ctx["report_hash"] != report["report_hash"]
                or ctx["subject_id"] != self.subject_id
                or q["status"] != ("deferred" if deferred else "resolved")
                or q["resolved_at"] != (None if deferred else last["decided_at"])
            ):
                raise IntegrityError("inconsistent reassessment decision")
        return q, report, last

    def decide(
        self,
        db: Any,
        rid: str,
        settings: CognitionSettings,
        stamp: str,
        decision: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        from .topic_system import ResearchTopicStore

        q, report, last = self._request(db, rid)
        if q["status"] == "resolved":
            if last and last["decision"] == decision and last["reason"] == reason:
                return dict(last)
            raise IntegrityError("closed reassessment")
        tid = q["topic_id"]
        topic = ResearchTopicStore(self.database, self.subject_id)._get(db, tid)
        current = self._head(db, tid)["report_id"] == q["report_id"]
        terminal = topic["status"] in {"withdrawn", "completed", "evolving"}
        if current and not terminal and decision in (None, "select_for_research"):
            live = self._live(db, topic, settings, local_only=decision is None)
            current = self._matches(report, live)
            if not current and decision is None:
                self._save(db, live, stamp)
        used = db.execute(
            "SELECT count(*) FROM model_calls WHERE subject_id=? AND purpose LIKE "
            "'research_%' AND substr(created_at,1,10)=?",
            (self.subject_id, stamp[:10]),
        ).fetchone()[0]
        goals = [
            dict(g)
            for g in db.execute(
                "SELECT goal_id,status,priority FROM goals WHERE subject_id=? AND goal_id IN "
                "(SELECT target_id FROM research_topic_links WHERE subject_id=? AND "
                "topic_id=? AND link_type='goal')",
                (self.subject_id, self.subject_id, tid),
            )
        ]
        interest = (report["interest_context"] or {}).get("disposition")
        context = dict(
            subject_id=self.subject_id,
            topic_id=tid,
            topic_status=topic["status"],
            revision=topic["current_revision"],
            report_hash=report["report_hash"],
            invalidated=report["invalidated_events"],
            interest=interest,
            goals=goals,
            gain=topic["information_gain"],
            cost=topic["resource_cost"],
            calls_used=used,
            limit=settings.max_research_model_calls_per_day,
            enabled=settings.enabled,
        )
        eligible = (
            current
            and not terminal
            and settings.enabled
            and used < settings.max_research_model_calls_per_day
            and topic["status"] != "paused"
            and all(g["status"] in ("active", "candidate") for g in goals)
        )
        if decision is None:
            if terminal or not current:
                decision, reason = "abandon", "Topic closed or report superseded"
            elif interest == "release":
                decision, reason = "abandon", "Interest released; no change to existing goals"
            elif not eligible:
                decision, reason = "defer", "Resource or goal constraints"
            elif (
                interest in {"sustain", "reconsider"}
                or any(g["status"] == "active" for g in goals)
                or (not interest and topic["information_gain"] > topic["resource_cost"])
            ):
                decision, reason = (
                    "select_for_research",
                    "Sustained interest, active goal or prior net information gain",
                )
            else:
                decision, reason = "defer", "Insufficient current interest or expected gain"
        if decision == "select_for_research" and not eligible:
            raise IntegrityError("ineligible reassessment")
        if (
            decision not in {"defer", "abandon", "select_for_research", "resolve"}
            or not reason.strip()
            or len(reason) > 2000
        ):
            raise ValueError("invalid reassessment decision")
        payload = dict(
            request_id=rid,
            decision=decision,
            reason=reason,
            context_json=canonical_json(context),
            decided_at=stamp,
        )
        if last and all(last[k] == v for k, v in payload.items()):
            return dict(last)
        payload["decision_hash"] = content_hash(payload)
        cursor = db.execute(
            "INSERT INTO research_report_decisions(request_id,decision,reason,"
            "context_json,decided_at,decision_hash) VALUES(:request_id,:decision,:reason,"
            ":context_json,:decided_at,:decision_hash)",
            payload,
        )
        return dict(sequence=cursor.lastrowid, **payload)

    @contextmanager
    def maintenance(self, db: Any, tid: str, now: str) -> Iterator[None]:
        """Roll back only a recoverable item. The enclosing writer owns commit."""
        if not topic_policy.available(db, 140):
            yield
            return
        db.execute("SAVEPOINT report_item")
        try:
            yield
        except _LOCAL_FAILURES as error:
            db.execute("ROLLBACK TO report_item")
            reason = (
                "archive_unavailable"
                if isinstance(error, ArchiveUnavailableError)
                else "plan_binding"
            )
            retry = datetime.fromisoformat(now) + timedelta(hours=2)
            db.execute(
                """INSERT INTO research_report_holds(
                subject_id,topic_id,reason,attempts,failed_at,retry_at)
                VALUES(?,?,?,1,?,?) ON CONFLICT(subject_id,topic_id) DO UPDATE SET
                reason=excluded.reason,attempts=attempts+1,failed_at=excluded.failed_at,
                retry_at=excluded.retry_at""",
                (self.subject_id, tid, reason, now, retry.isoformat()),
            )
        db.execute("RELEASE report_item")

    def maintenance_holds(self) -> list[dict[str, Any]]:
        """Private, subject-scoped diagnostics. Never persist query text or exceptions."""
        with self.database.read_transaction() as db:
            if not topic_policy.available(db, 140):
                return []
            return [
                dict(row)
                for row in db.execute(
                    "SELECT topic_id,reason,attempts,failed_at,retry_at FROM research_report_holds "
                    "WHERE subject_id=? ORDER BY failed_at DESC,topic_id LIMIT 64",
                    (self.subject_id,),
                )
            ]

    def refresh_next(self, db: Any, settings: CognitionSettings, now: str) -> None:
        """Rotate through compared topics. Only a full rebuild can release a hold."""
        from .topic_system import ResearchTopicStore

        if not available(db):
            return
        holds = topic_policy.available(db, 140)
        eligible = (
            """ AND NOT EXISTS (SELECT 1 FROM research_report_holds h
            WHERE h.subject_id=l.subject_id AND h.topic_id=l.topic_id
            AND julianday(h.retry_at)>julianday(:now))"""
            if holds
            else ""
        )
        cursor = db.execute(
            "SELECT last_topic FROM research_report_cursor WHERE subject_id=?", (self.subject_id,)
        ).fetchone()
        for start in [cursor[0], ""] if cursor else [""]:
            row = db.execute(
                "SELECT topic_id FROM research_topic_links l WHERE subject_id=:subject "
                "AND link_type='hypothesis' AND topic_id>:start "
                + eligible
                + " ORDER BY topic_id LIMIT 1",
                dict(subject=self.subject_id, start=start, now=now),
            ).fetchone()
            if row:
                break
        if not row:
            return
        tid = row[0]
        with self.maintenance(db, tid, now):
            topic = ResearchTopicStore(self.database, self.subject_id)._get(db, tid)
            head = self._head(db, tid)
            old = self._read(head) if head else None
            live = self._live(db, topic, settings)
            # Admitting a new pair temporarily hides the previous comparison.
            transient = topic["status"] == "gathering" and not live["invalidated_events"]
            if live["history"] and not transient and (not old or not self._matches(old, live)):
                self._save(db, live, now)
            if holds:
                db.execute(
                    "DELETE FROM research_report_holds WHERE subject_id=? AND topic_id=?",
                    (self.subject_id, tid),
                )
        db.execute(
            "INSERT INTO research_report_cursor VALUES(?,?) ON CONFLICT(subject_id) "
            "DO UPDATE SET last_topic=excluded.last_topic",
            (self.subject_id, tid),
        )

    def accept_new_comparison(
        self, db: Any, topic_id: str, call_id: str, settings: CognitionSettings, stamp: str
    ) -> None:
        """Only newly committed reviews qualify, never a cursor backfill or context edit."""
        from .topic_policy import available as schema_available
        from .topic_system import ResearchTopicStore

        if not schema_available(db, 138):
            return
        topic = ResearchTopicStore(self.database, self.subject_id)._get(db, topic_id)
        if topic["status"] != "candidate":
            return
        live = self._live(db, topic, settings, local_only=False)
        if (
            live["status"] != "reviewed"
            or not live["history"]
            or live["history"][-1]["call_id"] != call_id
        ):
            return
        if (
            live["uncertainties"]["origin_overlap"]
            or live["uncertainties"]["non_supporting_claims"]
            or len(live["current_findings"]) < 2
            or not any(
                f["state"] in ("provisional", "contested", "weakened")
                for f in live["current_findings"]
            )
        ):
            return
        screen = live.get("origin_screen")
        # A secondary source is not by itself proof of a *shared* origin.
        # It can still support ordinary comparison, never higher-grade support.
        if screen and screen["edges"]:
            return
        if len({v["content_hash"] for v in live["sources"].values()}) < 2:
            return
        saved = self._save(db, live, stamp)
        rid = saved["report_id"]
        report = self._read(saved)
        if not self._matches(report, live) or self._head(db, live["topic_id"])["report_id"] != rid:
            return
        # _live rebuilt all citations inside this same transaction.
        self._record_delivery(db, rid, {**report, "report_id": rid}, _NOTEBOOK_CRITERIA, stamp)

    def admit_selected(self, db: Any, parent: str, question: str, stamp: str) -> None:
        """Record admission only after follow_up selects a fresh pair within budget.

        Explicit queued decisions stay authoritative. Legacy topics without a
        receipt keep their pre-existing independent discovery path.
        """
        from .topic_policy import available as schema_available
        from .topic_system import ResearchTopicStore

        if not schema_available(db, 138):
            return
        head = self._head(db, parent)
        if not head:
            return
        rid = head["report_id"]
        report = self._read(head)
        if (
            not report["history"]
            or (report["history"][-1]["next_question"] or "").strip() != question.strip()
            or report["follow_on_topics"]
            or len(question.strip()) < 3
        ):
            return
        receipt = db.execute(
            "SELECT * FROM research_report_deliveries WHERE subject_id=? AND report_id=? "
            "AND criteria_hash=?",
            (self.subject_id, rid, content_hash(_NOTEBOOK_CRITERIA)),
        ).fetchone()
        if (
            not receipt
            or db.execute(
                "SELECT 1 FROM research_report_followups WHERE subject_id=? AND report_id=?",
                (self.subject_id, rid),
            ).fetchone()
        ):
            return
        self.checked_receipt(receipt, report)
        topic = ResearchTopicStore(self.database, self.subject_id)._get(db, parent)
        if not self._matches(report, self._live(db, topic, CognitionSettings())):
            return
        self._queue_followups(db, rid, report, stamp)
        row = db.execute(
            "SELECT followup_id FROM research_report_followups WHERE subject_id=? "
            "AND report_id=? AND question_hash=?",
            (self.subject_id, rid, content_hash(question.strip())),
        ).fetchone()
        self._decide_connection(
            db,
            row[0],
            "admit",
            "Selected after two fresh distinct readings within the inquiry backlog limit.",
            stamp,
            local_only=True,
        )

    @staticmethod
    def delivery_receipt(report: dict[str, Any], criteria: tuple[str, ...]) -> dict[str, Any]:
        return ResearchReportStore._delivery_receipt(
            _ReceiptReview(report), criteria, report.get("report_id")
        )

    @staticmethod
    def _delivery_receipt(
        review: _ReceiptReview, criteria: tuple[str, ...], report_id: str | None
    ) -> dict[str, Any]:
        report = review.report
        if report.get("format") != "noyra-research-report/v1":
            raise IntegrityError("research delivery report format is invalid")
        if report.get("status") != "reviewed":
            raise IntegrityError("research delivery requires a reviewed report")
        if report.get("invalidated_events"):
            raise IntegrityError("research delivery contains invalidated evidence")
        sources = report.get("sources")
        if not isinstance(sources, dict) or not sources:
            raise IntegrityError("research delivery has no cited sources")
        if any(not isinstance(v, dict) or v.get("issues") for v in sources.values()):
            raise IntegrityError("research delivery has ineligible citations")
        if not criteria:
            raise IntegrityError("missing delivery criteria")
        if any(
            not isinstance(v.get("content_hash"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", v["content_hash"])
            for v in sources.values()
        ):
            raise IntegrityError("research delivery has no content hashes")
        distinct = len({v["content_hash"] for v in sources.values()})
        quality = None
        failures = []
        for index, criterion in enumerate(criteria):
            count = re.fullmatch(
                r"noyra-check/v1:distinct-content:([1-9]|1[0-2])", criterion.strip()
            )
            level = re.fullmatch(
                r"noyra-check/v2:evidence-level:L([12]|[34]:[ABC])", criterion.strip()
            )
            if count:
                passed = distinct >= int(count[1])
            elif level and report.get("origin_screen"):
                if quality is None:
                    quality = review.grade()
                requirement = level[1]
                minimum = int(requirement[0])
                passed = (
                    quality["level"] >= minimum
                    if minimum <= 2
                    else any(
                        f["slot"] == requirement[-1] and f["level"] >= minimum
                        for f in quality["findings"]
                    )
                )
            else:
                raise IntegrityError("research delivery criterion is unsupported")
            if not passed:
                failures.append(index)
        if failures:
            raise IntegrityError(f"research delivery criteria failed: {failures}")
        body = dict(
            format="noyra-research-delivery/v1",
            report_id=report_id,
            report_hash=report["report_hash"],
            criteria=list(criteria),
            criteria_hash=content_hash(criteria),
            passed_indices=list(range(len(criteria))),
            measurements={
                "distinct_contents": distinct,
                "cited_sources": len(sources),
                "history_reviews": len(report.get("history", [])),
                "current_findings": len(report.get("current_findings", [])),
            },
            evidence_scope="cited_observations_and_versioned_judgments_not_model_self_report",
        )
        if quality is not None:
            body.update(
                format="noyra-research-delivery/v2",
                evidence_review=quality,
                evidence_scope="documentary_signals_per_hypothesis_not_truth_or_ownership",
            )
        return {**body, "acceptance_hash": content_hash(body)}

    def accept_delivery(
        self, report_id: str, criteria: tuple[str, ...], *, now: str | None = None
    ) -> dict[str, Any]:
        stamp = now or utc_now()
        with self.database.transaction() as db:
            row = db.execute(
                "SELECT * FROM research_report_versions WHERE subject_id=? AND report_id=?",
                (self.subject_id, report_id),
            ).fetchone()
            report = {**self._read(row), "report_id": report_id}
            self._require_current(db, report_id, report)
            result = self._record_delivery(db, report_id, report, criteria, stamp)
            self._queue_followups(db, report_id, report, stamp)
            return result

    def _record_delivery(
        self, db: Any, report_id: str, report: dict[str, Any], criteria: tuple[str, ...], stamp: str
    ) -> dict[str, Any]:
        receipt = self.delivery_receipt(report, criteria)
        existing = db.execute(
            "SELECT * FROM research_report_deliveries WHERE subject_id=? AND report_id=? "
            "AND criteria_hash=?",
            (self.subject_id, report_id, receipt["criteria_hash"]),
        ).fetchone()
        if existing:
            stored = strict_json_loads(existing["acceptance_json"])
            if (
                not isinstance(stored, dict)
                or stored != receipt
                or existing["acceptance_hash"] != receipt["acceptance_hash"]
            ):
                raise IntegrityError("stored research delivery was altered")
            return dict(existing)
        delivery_id = new_id("rdelivery")
        db.execute(
            "INSERT INTO research_report_deliveries VALUES(?,?,?,?,?,?,?,?)",
            (
                delivery_id,
                self.subject_id,
                report["topic_id"],
                report_id,
                receipt["criteria_hash"],
                receipt["acceptance_hash"],
                canonical_json(receipt),
                stamp,
            ),
        )
        return dict(
            db.execute(
                "SELECT * FROM research_report_deliveries WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
        )

    def _require_current(
        self, db: Any, rid: str, report: dict[str, Any], *, local_only: bool = False
    ) -> None:
        from .topic_system import ResearchTopicStore

        topic = ResearchTopicStore(self.database, self.subject_id)._get(db, report["topic_id"])
        if self._head(db, report["topic_id"])["report_id"] != rid or not self._matches(
            report, self._live(db, topic, CognitionSettings(), local_only=local_only)
        ):
            raise IntegrityError("report is no longer current")

    def _queue_followups(self, db: Any, report_id: str, report: dict[str, Any], stamp: str) -> None:
        # follow_on_topics holds child identifiers, never question text.
        if (
            report.get("status") != "reviewed"
            or report["follow_on_topics"]
            or not report["history"]
        ):
            return
        question = report["history"][-1]["next_question"]
        if question and 3 <= len(question.strip()) <= 2000:
            clean = question.strip()
            db.execute(
                "INSERT OR IGNORE INTO research_report_followups "
                "(followup_id,subject_id,report_id,question,question_hash,status,created_at) "
                "VALUES(?,?,?,?,?,'pending',?)",
                (new_id("rfollow"), self.subject_id, report_id, clean, content_hash(clean), stamp),
            )

    def followups(self, *, status: str | None = None) -> list[dict[str, Any]]:
        with self.database.read_transaction() as db:
            if status is None:
                rows = db.execute(
                    "SELECT * FROM research_report_followups WHERE subject_id=? "
                    "ORDER BY created_at,followup_id",
                    (self.subject_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM research_report_followups WHERE subject_id=? AND status=? "
                    "ORDER BY created_at,followup_id",
                    (self.subject_id, status),
                ).fetchall()
            result = []
            for row in rows:
                if content_hash(row["question"]) != row["question_hash"]:
                    raise IntegrityError("research follow-up hash mismatch")
                report = self._read(
                    db.execute(
                        "SELECT * FROM research_report_versions WHERE report_id=?",
                        (row["report_id"],),
                    ).fetchone()
                )
                if row["subject_id"] != self.subject_id or report["topic_id"] is None:
                    raise IntegrityError("research follow-up binding is invalid")
                result.append(dict(row))
            return result

    def decide_followup(
        self, followup_id: str, decision: str, *, reason: str, now: str | None = None
    ) -> dict[str, Any]:
        if (
            decision not in {"defer", "abandon", "admit"}
            or not reason.strip()
            or len(reason) > 2000
        ):
            raise ValueError("invalid research follow-up decision")
        stamp = now or utc_now()
        with self.database.transaction() as db:
            return self._decide_connection(db, followup_id, decision, reason, stamp)

    def _decide_connection(
        self,
        db: Any,
        followup_id: str,
        decision: str,
        reason: str,
        stamp: str,
        *,
        local_only: bool = False,
    ) -> dict[str, Any]:
        row = db.execute(
            "SELECT * FROM research_report_followups WHERE subject_id=? AND followup_id=?",
            (self.subject_id, followup_id),
        ).fetchone()
        if row is None or content_hash(row["question"]) != row["question_hash"]:
            raise IntegrityError("research follow-up is unavailable or altered")
        if row["status"] != "pending":
            raise IntegrityError("research follow-up is already decided")
        topic_id = row["topic_id"]
        if decision == "admit":
            from .topic_system import ensure_topic_connection

            parent = self._read(
                db.execute(
                    "SELECT * FROM research_report_versions WHERE report_id=?",
                    (row["report_id"],),
                ).fetchone()
            )
            self._require_current(db, row["report_id"], parent, local_only=local_only)
            delivery = db.execute(
                "SELECT * FROM research_report_deliveries WHERE subject_id=? "
                "AND report_id=? ORDER BY rowid LIMIT 1",
                (self.subject_id, row["report_id"]),
            ).fetchone()
            if (
                parent["status"] != "reviewed"
                or not parent["history"]
                or (parent["history"][-1]["next_question"] or "").strip() != row["question"]
                or delivery is None
                or parent["follow_on_topics"]
            ):
                raise IntegrityError("unverified follow-up")
            self.checked_receipt(delivery, parent)
            topic = ensure_topic_connection(db, self.subject_id, row["question"], now=stamp)
            if topic.topic_id == parent["topic_id"] or topic.status != "gathering":
                raise IntegrityError("ineligible follow-up topic")
            topic_id = topic.topic_id
            status = "admitted"
        else:
            status = "deferred" if decision == "defer" else "abandoned"
        db.execute(
            "UPDATE research_report_followups SET status=?,topic_id=?,reason=?,decided_at=? "
            "WHERE subject_id=? AND followup_id=? AND status='pending'",
            (status, topic_id, reason, stamp, self.subject_id, followup_id),
        )
        return dict(
            db.execute(
                "SELECT * FROM research_report_followups WHERE subject_id=? AND followup_id=?",
                (self.subject_id, followup_id),
            ).fetchone()
        )

    @classmethod
    def checked_receipt(cls, row: Any, report: dict[str, Any]) -> dict[str, Any]:
        return cls._checked_receipt(row, _ReceiptReview(report))

    @classmethod
    def _checked_receipt(cls, row: Any, review: _ReceiptReview) -> dict[str, Any]:
        report = review.report
        receipt = strict_json_loads(row["acceptance_json"])
        if (
            not isinstance(receipt, dict)
            or not isinstance(receipt.get("criteria"), list)
            or not all(isinstance(c, str) for c in receipt["criteria"])
        ):
            raise IntegrityError("invalid delivery criteria")
        expected = cls._delivery_receipt(review, tuple(receipt["criteria"]), row["report_id"])
        if (
            row["topic_id"] != report["topic_id"]
            or expected != receipt
            or row["acceptance_hash"] != receipt.get("acceptance_hash")
            or row["criteria_hash"] != receipt.get("criteria_hash")
        ):
            raise IntegrityError("research delivery acceptance mismatch")
        return expected

    def verify_delivery(self, delivery_id: str) -> dict[str, Any]:
        with self.database.read_transaction() as db:
            row = db.execute(
                "SELECT * FROM research_report_deliveries WHERE subject_id=? AND delivery_id=?",
                (self.subject_id, delivery_id),
            ).fetchone()
            if row is None:
                raise IntegrityError("research delivery is unavailable")
            report = self._read(
                db.execute(
                    "SELECT * FROM research_report_versions WHERE report_id=?", (row["report_id"],)
                ).fetchone()
            )
            receipt = self.checked_receipt(row, report)
            return dict(row, acceptance=receipt)

    @staticmethod
    def _unheld(db: Any) -> str:
        if not topic_policy.available(db, 140):
            return ""
        return """ AND NOT EXISTS (SELECT 1 FROM research_report_holds h
                WHERE h.subject_id=q.subject_id AND h.topic_id=q.topic_id) """

    def review_due(self, db: Any, settings: CognitionSettings, now: str) -> None:
        if not available(db):
            return
        rows = db.execute(
            """SELECT q.request_id,q.topic_id FROM research_report_reassessments q
            LEFT JOIN research_report_decisions d ON d.sequence=(SELECT max(sequence)
            FROM research_report_decisions WHERE request_id=q.request_id)
            WHERE q.subject_id=? AND (q.status='pending' OR (q.status='deferred' AND
            (d.sequence IS NULL OR julianday(d.decided_at)<=julianday(?)-2)))"""
            + self._unheld(db)
            + " ORDER BY coalesce(d.decided_at,q.created_at),q.request_id LIMIT 2",
            (self.subject_id, now),
        ).fetchall()
        for request, tid in rows:
            with self.maintenance(db, tid, now):
                self.decide(db, request, settings, now)

    def selected(self, db: Any, settings: CognitionSettings) -> list[dict[str, Any]]:
        return self.selection_page(db, settings)[0]

    def selection_page(
        self, db: Any, settings: CognitionSettings
    ) -> tuple[list[dict[str, Any]], list[int]]:
        """Read one bounded circular page. No write on preview, trim or model failure."""
        from .topic_system import ResearchTopicStore

        if not available(db):
            return [], []
        rotating = topic_policy.available(db, 140)
        cursor = (
            db.execute(
                "SELECT last_sequence FROM research_reassessment_cursor WHERE subject_id=?",
                (self.subject_id,),
            ).fetchone()
            if rotating
            else None
        )
        # Drive the keyset scan by the sequence primary key. Starting with the
        # request queue would re-sort every eligible head before applying LIMIT.
        query = """SELECT q.request_id,q.topic_id,d.sequence FROM research_report_decisions d
            CROSS JOIN research_report_reassessments q ON q.request_id=d.request_id
            JOIN research_report_versions v ON v.report_id=q.report_id AND v.subject_id=q.subject_id
            JOIN research_topics t ON t.topic_id=q.topic_id AND t.subject_id=q.subject_id
            WHERE q.subject_id=:subject AND d.decision='select_for_research'
            AND d.sequence=(SELECT max(sequence) FROM research_report_decisions
                WHERE request_id=q.request_id)
            AND t.current_revision=v.topic_revision
            AND v.rowid=(SELECT max(rowid) FROM research_report_versions
            WHERE subject_id=q.subject_id AND topic_id=q.topic_id)""" + self._unheld(db)
        result = []
        positions: list[int] = []
        last = None
        scanned = 0
        topics = ResearchTopicStore(self.database, self.subject_id)
        for window in (
            (" AND d.sequence<:position", " AND d.sequence>=:position") if cursor else ("",)
        ):
            rows = db.execute(
                query + window + " ORDER BY d.sequence DESC LIMIT :limit",
                dict(
                    subject=self.subject_id,
                    position=cursor[0] if cursor else None,
                    limit=_SCAN_LIMIT - scanned,
                ),
            )
            for rid, tid, sequence in rows:
                scanned += 1
                last = sequence if rotating else None
                _, report, _ = self._request(db, rid)
                topic = topics._get(db, tid)
                try:
                    live = self._live(db, topic, settings)
                except _LOCAL_FAILURES:
                    # Read-only preview: the rotating writer records/retries the hold.
                    continue
                if self._matches(report, live):
                    if rotating:
                        positions.append(sequence)
                    result.append(
                        dict(
                            topic_id=tid,
                            request_id=rid,
                            goal_ids=report["goals"],
                            question=topic["question"][:200],
                            invalidated_count=len(report["invalidated_events"]),
                            status="needs independent review; not evidence or authorization",
                        )
                    )
                    if len(result) == _OUTPUT_LIMIT:
                        return result, positions
            if scanned >= _SCAN_LIMIT:
                break
        # If every item is stale, progress past the entire window anyway.
        if not positions and last is not None:
            positions.append(last)
        return result, positions

    def advance_selection(self, db: Any, sequence: int) -> None:
        db.execute(
            """INSERT INTO research_reassessment_cursor VALUES(?,?)
            ON CONFLICT(subject_id) DO UPDATE SET last_sequence=excluded.last_sequence""",
            (self.subject_id, sequence),
        )


def available(db: Any) -> bool:
    return (
        int(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0])
        >= 136
    )


REASON = "research report evidence or context changed"
