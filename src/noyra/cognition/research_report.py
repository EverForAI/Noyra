"""Private, reproducible research reports over a bounded inquiry cycle."""

from __future__ import annotations

from typing import Any

from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.types import canonical_json, content_hash, new_id, strict_json_loads, utc_now
from noyra.world.store import ObservationStore, WorldClaimStore
from noyra.world.types import ClaimEvidenceAssessment

from . import inquiry, research_topics


def _citation(
    db: Any, store: ObservationStore, subject: str, event: str, revision: str, digest: str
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
    obs = store._from_row(store._materialize_row(row, connection=db))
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


def build_report(
    database: Database, db: Any, subject: str, topic: Any, dossier: dict[str, Any]
) -> dict[str, Any]:
    """Derive the report and every citation from one read snapshot, never a model summary."""
    from .research import topic_interest

    agenda = dossier["agenda_id"]
    reviews = inquiry.history(db, subject, agenda) if agenda else []
    pairs = research_topics._receipts(db, agenda) if reviews else []
    store = ObservationStore(database)
    sources: dict[str, dict[str, Any]] = {}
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
                db, store, subject, event, review["revisions"][event], digest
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

    def snapshot(
        self, topic_id: str, report: dict[str, Any], *, now: str | None = None
    ) -> dict[str, Any]:
        body = self._body(report)
        if body.get("topic_id") != topic_id or body.get("format") != "noyra-research-report/v1":
            raise IntegrityError("research report topic binding is invalid")
        created_at = now or utc_now()
        with self.database.transaction() as connection:
            topic = connection.execute(
                "SELECT topic_id,subject_id,current_revision FROM research_topics "
                "WHERE topic_id=? AND subject_id=?",
                (topic_id, self.subject_id),
            ).fetchone()
            if topic is None or int(topic["current_revision"]) != int(body["topic_revision"]):
                raise IntegrityError("research report topic revision is stale")
            previous = connection.execute(
                "SELECT report_id FROM research_report_versions WHERE subject_id=? AND topic_id=? "
                "ORDER BY created_at DESC,report_id DESC LIMIT 1",
                (self.subject_id, topic_id),
            ).fetchone()
            existing = connection.execute(
                "SELECT * FROM research_report_versions "
                "WHERE subject_id=? AND topic_id=? AND report_hash=?",
                (self.subject_id, topic_id, report["report_hash"]),
            ).fetchone()
            report_id = str(existing["report_id"]) if existing else new_id("rreport")
            if existing is None:
                connection.execute(
                    """INSERT INTO research_report_versions(
                    report_id,subject_id,topic_id,topic_revision,report_hash,report_json,status,
                    supersedes_report_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        report_id,
                        self.subject_id,
                        topic_id,
                        body["topic_revision"],
                        report["report_hash"],
                        canonical_json(report),
                        body["status"],
                        None if previous is None else previous["report_id"],
                        created_at,
                    ),
                )
            if body["status"] == "requires_reassessment":
                connection.execute(
                    """INSERT OR IGNORE INTO research_report_reassessments(
                    request_id,subject_id,topic_id,report_id,reason,status,created_at,resolved_at)
                    VALUES(?,?,?,?,?,'pending',?,NULL)""",
                    (
                        new_id("rrequest"),
                        self.subject_id,
                        topic_id,
                        report_id,
                        "research report evidence or context changed",
                        created_at,
                    ),
                )
            return dict(
                connection.execute(
                    "SELECT * FROM research_report_versions WHERE report_id=?", (report_id,)
                ).fetchone()
            )

    def versions(self, topic_id: str) -> list[dict[str, Any]]:
        with self.database.read_transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM research_report_versions WHERE subject_id=? AND topic_id=? "
                "ORDER BY created_at,report_id",
                (self.subject_id, topic_id),
            ).fetchall()
            return [dict(row) for row in rows]

    def load(self, report_id: str) -> dict[str, Any]:
        with self.database.read_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM research_report_versions WHERE subject_id=? AND report_id=?",
                (self.subject_id, report_id),
            ).fetchone()
        if row is None:
            raise IntegrityError("research report version is unavailable")
        report = strict_json_loads(row["report_json"])
        if not isinstance(report, dict):
            raise IntegrityError("research report version is not an object")
        if report.get("report_hash") != row["report_hash"]:
            raise IntegrityError("stored research report hash mismatch")
        self._body(report)
        return report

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
            return [dict(row) for row in rows]

    def resolve_reassessment(self, request_id: str, *, now: str | None = None) -> None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM research_report_reassessments WHERE subject_id=? AND request_id=?",
                (self.subject_id, request_id),
            ).fetchone()
            if row is None:
                raise IntegrityError("research reassessment request is unavailable")
            connection.execute(
                "UPDATE research_report_reassessments SET status='resolved',resolved_at=? "
                "WHERE subject_id=? AND request_id=? AND status='pending'",
                (now or utc_now(), self.subject_id, request_id),
            )
