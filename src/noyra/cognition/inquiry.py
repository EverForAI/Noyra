"""Private inquiry notebook. No search calls, goal transitions or writes to beliefs."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from noyra.core.errors import IntegrityError
from noyra.core.types import canonical_json, content_hash

from . import research_quality, research_topics, topic_policy
from .discovery import host_key
from .types import IntrinsicThoughtProposal

_REVIEW = "inquiry-review-v1:"
_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:a-z0-9]+", re.I)


class EvidencePosition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    event_id: str = Field(min_length=1, max_length=256)
    revision_id: str = Field(min_length=1, max_length=256)
    relation: Literal["support", "counter", "unrelated", "uncertain"]


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    slot: Literal["A", "B", "C"]
    statement: str = Field(min_length=1, max_length=240)
    falsifier: str = Field(min_length=1, max_length=320)
    rationale: str = Field(min_length=1, max_length=400)
    evidence: tuple[EvidencePosition, ...] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def distinct(self) -> Hypothesis:
        if not research_topics.identity(self.statement) or not all(
            x.strip() for x in (self.statement, self.falsifier, self.rationale)
        ):
            raise ValueError("empty hypothesis field")
        if len({item.event_id for item in self.evidence}) != 2:
            raise ValueError("duplicate inquiry event")
        return self


class InquiryProposal(IntrinsicThoughtProposal):
    hypotheses: tuple[Hypothesis, ...] = Field(max_length=3)

    @model_validator(mode="after")
    def alternatives(self) -> InquiryProposal:
        size = len(self.hypotheses)
        if (
            size == 1
            or len({h.slot for h in self.hypotheses}) != size
            or len({research_topics.identity(h.statement) for h in self.hypotheses}) != size
        ):
            raise ValueError("supply distinct alternatives or abstain")
        return self


class ReviewConflict(ValueError):
    """The submitted comparison cannot be applied to this evidence epoch."""


def history(db: Any, subject: str, agenda: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT r.reason FROM thought_agenda_revisions r JOIN thought_agenda_items a "
        "ON a.agenda_id=r.agenda_id WHERE a.subject_id=? AND r.agenda_id=? "
        "AND r.reason GLOB ? ORDER BY r.rowid LIMIT 4",
        (subject, agenda, _REVIEW + "*"),
    ).fetchall()
    result: list[dict[str, Any]] = []
    if len(rows) > 3:
        raise IntegrityError("too many inquiry reviews")
    for row in rows:
        try:
            record = json.loads(row[0][len(_REVIEW) :])
            episode = db.execute(
                "SELECT proposal_json,proposal_hash,created_at FROM thought_episodes "
                "WHERE subject_id=? AND agenda_id=? AND model_call_id=?",
                (subject, agenda, record["call"]),
            ).fetchone()
            if episode is None or episode[1] != record["proposal"]:
                raise IntegrityError("inquiry review binding mismatch")
            payload = json.loads(episode[0])
            if content_hash(payload) != episode[1]:
                raise IntegrityError("inquiry proposal hash mismatch")
            proposal = InquiryProposal.model_validate_json(episode[0])
            refs = record["revisions"]
            if (
                not isinstance(refs, dict)
                or len(refs) != 2
                or sorted(refs) != record["events"]
                or any(old["events"] == record["events"] for old in result)
                or not isinstance(record["origins"], list)
                or not all(isinstance(v, str) for v in record["origins"])
                or not isinstance(record["shared_origin_signal"], bool)
                or not isinstance(record["repeated_origin_signal"], bool)
                or not isinstance(record.get("related_origin_signal", False), bool)
                or not isinstance(record.get("related_revisions", []), list)
                or len(record.get("related_revisions", [])) > 9
                or not all(isinstance(v, str) for v in record.get("related_revisions", []))
                or record.get("related_revisions", [])
                != sorted(set(record.get("related_revisions", [])))
                or (
                    "related_context_hash" in record
                    and (
                        not isinstance(record["related_context_hash"], str)
                        or re.fullmatch(r"[0-9a-f]{64}", record["related_context_hash"]) is None
                    )
                )
                or not proposal.hypotheses
                or _states(proposal, refs, {**record, "previous": _previous(result)})
                != record["states"]
            ):
                raise IntegrityError("inquiry history does not replay")
            record.update(
                created_at=episode[2],
                hypotheses=payload["hypotheses"],
                next_question=payload["next_question"],
                summary=payload["summary"],
            )
            result.append(record)
        except (ValueError, TypeError, KeyError) as exc:
            raise IntegrityError("invalid inquiry review") from exc
    return result


def materials(
    db: Any, subject: str, agenda: str, cold: research_topics.LocalReadings | None = None
) -> dict[str, dict[str, Any]]:
    """Load exact current claim evidence and exclude explicitly stale observations."""
    result = {}
    traces = {}
    for anchor in research_topics.anchors(db, subject, agenda):
        event = anchor["event_id"]
        row = db.execute(
            """SELECT r.revision_id,r.proposition,o.content_hash,s.url,
            substr(o.content,1,4096),coalesce(a.stance,'unclassified'),
            coalesce(a.basis,'unknown'),coalesce(a.freshness,'unknown'),o.content_archive_key,
            o.canonical_url
            FROM observations o JOIN world_sources s ON s.source_id=o.source_id
            JOIN world_claims w ON w.subject_id=o.subject_id
            JOIN world_claim_revisions r ON r.claim_id=w.claim_id
              AND r.revision_number=w.current_revision
            LEFT JOIN world_claim_revision_evidence a ON a.subject_id=o.subject_id
              AND a.claim_id=w.claim_id AND a.revision_id=r.revision_id
              AND a.observation_id=o.observation_id
            WHERE o.subject_id=? AND o.event_id=? AND w.status='active' AND r.status='active'
            AND s.subject_id=o.subject_id
            AND length(r.proposition)<=320 AND json_array_length(r.evidence_observation_ids_json)=1
            AND json_extract(r.evidence_observation_ids_json,'$[0]')=o.observation_id
            AND coalesce(a.freshness,'unknown')!='stale'
            ORDER BY w.updated_at DESC,w.claim_id LIMIT 1""",
            (subject, event),
        ).fetchone()
        if row:
            body = row[4]
            if row[8] is not None:
                body = cold.prefix(db, event) if cold else None
                if body is None:
                    continue
            keys = {
                content_hash(["host", host_key(row[3])]),
                row[2],
                content_hash(["claim", research_topics.identity(row[1])]),
            }
            dois = {doi.rstrip(".,;").casefold() for doi in _DOI.findall(row[3] + " " + body)}
            # Very long bibliographies cannot establish independent provenance.
            if len(dois) > 16:
                return {}
            keys.update(content_hash(["doi", doi]) for doi in dois)
            traces[event] = research_quality.trace(row[9], body)
            keys.add(content_hash(["host", host_key(row[9])]))
            keys.update(traces[event].origin_keys())
            result[event] = dict(
                revision_id=row[0],
                proposition=row[1],
                origins=sorted(keys),
                evidence_stance=row[5],
                evidence_basis=row[6],
                evidence_freshness=row[7],
            )
    if len(traces) == 2:
        left, right = traces.values()
        # A common marker prevents a pair of mirrors from acting as two
        # independent votes. The actual signals are not model instructions.
        if research_quality.overlap(left, right):
            marker = content_hash(["dependent-pair", sorted(traces)])
            for item in result.values():
                item["origins"] = sorted([*item["origins"], marker])
    return result


def related_materials(
    db: Any, subject: str, agenda: str, cold: research_topics.LocalReadings | None = None
) -> list[dict[str, Any]]:
    """Recall a small, explicit related-topic sample as context, never as current proof."""
    linked = db.execute(
        """SELECT topic_id FROM research_topic_links WHERE subject_id=?
        AND link_type='agenda' AND target_id=? AND relation='topic_agenda' LIMIT 2""",
        (subject, agenda),
    ).fetchall()
    if len(linked) != 1:
        return []
    topic_id = linked[0][0]
    neighbors = db.execute(
        """SELECT DISTINCT CASE WHEN source_id=? THEN target_id ELSE source_id END AS topic_id
        FROM research_topic_edges WHERE subject_id=? AND kind='related'
        AND (source_id=? OR target_id=?) ORDER BY topic_id LIMIT 3""",
        (topic_id, subject, topic_id, topic_id),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for (related_id,) in neighbors:
        topic = db.execute(
            "SELECT question FROM research_topics WHERE subject_id=? AND topic_id=?",
            (subject, related_id),
        ).fetchone()
        prior_agenda = db.execute(
            """SELECT target_id FROM research_topic_links WHERE subject_id=? AND topic_id=?
            AND link_type='agenda' AND relation='topic_agenda' ORDER BY rowid DESC LIMIT 1""",
            (subject, related_id),
        ).fetchone()
        if topic is None or prior_agenda is None:
            continue
        prior = materials(db, subject, prior_agenda[0], cold)
        claims = [
            dict(
                event_id=event,
                revision_id=value["revision_id"],
                proposition=value["proposition"][:320],
                origins=value["origins"],
            )
            for event, value in prior.items()
        ][:3]
        if claims:
            result.append(dict(topic_id=related_id, question=topic[0][:320], claims=claims))
    return result


def _public_related_materials(related: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        dict(
            topic_id=topic["topic_id"],
            question=topic["question"],
            claims=[
                {key: value for key, value in claim.items() if key != "origins"}
                for claim in topic["claims"]
            ],
        )
        for topic in related
    ]


def related_context_hash(
    db: Any, subject: str, agenda: str, cold: research_topics.LocalReadings | None = None
) -> str:
    return content_hash(_public_related_materials(related_materials(db, subject, agenda, cold)))


def comparison(
    db: Any, subject: str, agenda: str, cold: research_topics.LocalReadings | None = None
) -> dict[str, Any] | None:
    return _compare_cycle(db, subject, agenda, materials(db, subject, agenda, cold), cold)


def _compare_cycle(
    db: Any,
    subject: str,
    agenda: str,
    sources: dict[str, dict[str, Any]],
    cold: research_topics.LocalReadings | None = None,
) -> dict[str, Any] | None:
    related = related_materials(db, subject, agenda, cold)
    result = _comparison(sources, history(db, subject, agenda), related)
    if result is not None:
        result["related_prior_topics"] = _public_related_materials(related)
        result["related_revisions"] = sorted(
            {claim["revision_id"] for topic in related for claim in topic["claims"]}
        )
        result["related_context_hash"] = content_hash(result["related_prior_topics"])
    if result is not None and topic_policy.available(db):
        # Start new hypotheses, not a clean provenance slate.
        past = db.execute(
            """SELECT old.target_id FROM research_topic_links l
            JOIN research_topic_links old ON old.topic_id=l.topic_id AND old.subject_id=l.subject_id
            AND old.link_type='agenda' AND old.rowid<l.rowid
            WHERE l.subject_id=? AND l.link_type='agenda' AND l.target_id=?
            ORDER BY old.rowid DESC LIMIT 3""",
            (subject, agenda),
        ).fetchall()
        if past:
            current = {key for item in sources.values() for key in item["origins"]}
            if any(
                current.intersection(review["origins"])
                for (old,) in past
                for review in history(db, subject, old)
            ):
                result["repeated_origin_signal"] = True
    return result


def _previous(prior: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not prior:
        return []
    return [
        dict(slot=h["slot"], statement=h["statement"], state=prior[-1]["states"][h["slot"]])
        for h in prior[-1]["hypotheses"]
    ]


def _comparison(
    sources: dict[str, dict[str, Any]],
    prior: list[dict[str, Any]],
    related: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    if len(sources) != 2:
        return None
    if any(set(r["events"]) == set(sources) for r in prior):
        return None
    left, right = sources.values()
    groups = set(left["origins"]) & set(right["origins"])
    previous = {key for r in prior for key in r["origins"]}
    related_origins = {
        key for topic in (related or []) for claim in topic["claims"] for key in claim["origins"]
    }
    current_origins = {key for source in sources.values() for key in source["origins"]}
    related_overlap = bool(current_origins.intersection(related_origins))
    return dict(
        claims=[
            dict(
                event_id=e,
                revision_id=v["revision_id"],
                proposition=v["proposition"],
                evidence_stance=v["evidence_stance"],
                evidence_basis=v["evidence_basis"],
                evidence_freshness=v["evidence_freshness"],
            )
            for e, v in sources.items()
        ],
        shared_origin_signal=bool(groups),
        repeated_origin_signal=(
            any(previous.intersection(v["origins"]) for v in sources.values()) or related_overlap
        ),
        related_origin_signal=related_overlap,
        previous=_previous(prior),
    )


def adjudicate(
    db: Any,
    subject: str,
    agenda: str,
    call: str,
    proposal: InquiryProposal,
    supplied: dict[str, Any],
    cold: research_topics.LocalReadings | None = None,
) -> str:
    sources = materials(db, subject, agenda, cold)
    current = _compare_cycle(db, subject, agenda, sources, cold)
    if not current or current != supplied:
        raise ReviewConflict
    refs = {v["event_id"]: v["revision_id"] for v in current["claims"]}
    states = _states(proposal, refs, current)
    origins = {k for row in sources.values() for k in row["origins"]}
    return _REVIEW + canonical_json(
        dict(
            call=call,
            proposal=content_hash(proposal.model_dump(mode="json")),
            events=sorted(refs),
            revisions=refs,
            origins=sorted(origins),
            states=states,
            shared_origin_signal=current["shared_origin_signal"],
            repeated_origin_signal=current["repeated_origin_signal"],
            related_revisions=current.get("related_revisions", []),
            related_origin_signal=current.get("related_origin_signal", False),
            related_context_hash=current.get("related_context_hash", content_hash([])),
        )
    )


def _states(
    proposal: InquiryProposal, refs: dict[str, str], current: dict[str, Any]
) -> dict[str, str]:
    if not set(refs).issubset(proposal.source_event_ids):
        raise ReviewConflict
    previous = {h["slot"]: h for h in current["previous"]}
    if previous and set(previous) != {h.slot for h in proposal.hypotheses}:
        raise ReviewConflict
    states: dict[str, str] = {}
    for h in proposal.hypotheses:
        if {v.event_id: v.revision_id for v in h.evidence} != refs:
            raise ReviewConflict
        old = previous.get(h.slot)
        if old and old["statement"] != h.statement:
            raise ReviewConflict
        signals = [v.relation for v in h.evidence]
        state = old["state"] if old else "untested"
        if "counter" in signals and "support" in signals:
            state = "contested"
        elif "counter" in signals:
            state = "weakened"
            if (old and old["state"] == "withdrawn") or (
                signals.count("counter") == 2
                and not current["shared_origin_signal"]
                and not current["repeated_origin_signal"]
            ):
                state = "withdrawn"
        elif "uncertain" in signals:
            state = (
                "contested" if old and old["state"] in {"provisional", "contested"} else "untested"
            )
        elif (
            signals.count("support") == 2
            and not current["shared_origin_signal"]
            and not current["repeated_origin_signal"]
        ):
            state = "provisional" if state in ("untested", "provisional") else "contested"
        states[h.slot] = state
    return states
