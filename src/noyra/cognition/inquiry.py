"""Private inquiry notebook. No search calls, goal transitions or writes to beliefs."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from noyra.core.errors import IntegrityError
from noyra.core.types import canonical_json, content_hash

from . import research_topics, topic_policy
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


def materials(db: Any, subject: str, agenda: str) -> dict[str, dict[str, Any]]:
    """Use short, single-observation claims. Never copy page bodies into private thought."""
    result = {}
    for anchor in research_topics.anchors(db, subject, agenda):
        event = anchor["event_id"]
        row = db.execute(
            """SELECT r.revision_id,r.proposition,o.content_hash,s.url,
            substr(o.content,1,4096)
            FROM observations o JOIN world_sources s ON s.source_id=o.source_id
            JOIN causal_links l ON l.source_type='observation' AND l.source_id=o.observation_id
            AND l.subject_id=o.subject_id AND l.target_type='world_claim' AND l.relation='supports'
            JOIN world_claims w ON w.claim_id=l.target_id AND w.subject_id=o.subject_id
            JOIN world_claim_revisions r ON r.claim_id=w.claim_id
            AND r.revision_number=w.current_revision
            WHERE o.subject_id=? AND o.event_id=? AND w.status='active' AND r.status='active'
            AND o.content_archive_key IS NULL AND s.subject_id=o.subject_id
            AND length(r.proposition)<=320 AND json_array_length(r.evidence_observation_ids_json)=1
            AND json_extract(r.evidence_observation_ids_json,'$[0]')=o.observation_id
            ORDER BY w.updated_at DESC,w.claim_id LIMIT 1""",
            (subject, event),
        ).fetchone()
        if row:
            keys = {
                content_hash(["host", host_key(row[3])]),
                row[2],
                content_hash(["claim", research_topics.identity(row[1])]),
            }
            dois = {doi.rstrip(".,;").casefold() for doi in _DOI.findall(row[3] + " " + row[4])}
            # Very long bibliographies cannot establish independent provenance.
            if len(dois) > 16:
                return {}
            keys.update(content_hash(["doi", doi]) for doi in dois)
            result[event] = dict(revision_id=row[0], proposition=row[1], origins=sorted(keys))
    return result


def comparison(db: Any, subject: str, agenda: str) -> dict[str, Any] | None:
    return _compare_cycle(db, subject, agenda, materials(db, subject, agenda))


def _compare_cycle(
    db: Any, subject: str, agenda: str, sources: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    result = _comparison(sources, history(db, subject, agenda))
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
    sources: dict[str, dict[str, Any]], prior: list[dict[str, Any]]
) -> dict[str, Any] | None:
    if len(sources) != 2:
        return None
    if any(set(r["events"]) == set(sources) for r in prior):
        return None
    left, right = sources.values()
    groups = set(left["origins"]) & set(right["origins"])
    previous = {key for r in prior for key in r["origins"]}
    return dict(
        claims=[
            dict(event_id=e, revision_id=v["revision_id"], proposition=v["proposition"])
            for e, v in sources.items()
        ],
        shared_origin_signal=bool(groups),
        repeated_origin_signal=any(previous.intersection(v["origins"]) for v in sources.values()),
        previous=_previous(prior),
    )


def adjudicate(
    db: Any,
    subject: str,
    agenda: str,
    call: str,
    proposal: InquiryProposal,
    supplied: dict[str, Any],
) -> str:
    sources = materials(db, subject, agenda)
    current = _compare_cycle(db, subject, agenda, sources)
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
        elif (
            signals.count("support") == 2
            and not current["shared_origin_signal"]
            and not current["repeated_origin_signal"]
        ):
            state = "provisional" if state in ("untested", "provisional") else "contested"
        states[h.slot] = state
    return states
