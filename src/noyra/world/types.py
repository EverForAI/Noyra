from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .feed import FeedItem

from pydantic import BaseModel, ConfigDict, Field, field_validator

SourceType = Literal["news", "rss", "web", "api"]
SourceStatus = Literal["candidate", "active", "blocked"]


@dataclass(frozen=True)
class SourceRecord:
    source_id: str
    subject_id: str
    name: str
    url: str
    source_type: str
    trust_score: float
    status: str
    state_hash: str
    current_revision: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class FetchedDocument:
    url: str
    title: str | None
    content: str
    content_hash: str
    media_type: str
    injection_signals: tuple[str, ...]
    etag: str | None
    last_modified: str | None
    fetched_at: str
    feed_items: tuple[FeedItem, ...] | None = None
    links: tuple[str, ...] = ()


@dataclass(frozen=True)
class ObservationRecord:
    observation_id: str
    subject_id: str
    source_id: str
    event_id: str
    canonical_url: str
    title: str | None
    content: str
    content_hash: str
    media_type: str
    injection_signals: tuple[str, ...]
    fetched_at: str
    status: str


class ClaimProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    proposition: str = Field(min_length=1, max_length=20_000)
    confidence: float = Field(ge=0, le=1)

    @field_validator("proposition")
    @classmethod
    def reject_blank_claim(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("claim proposition cannot be blank")
        return value


class ClaimEvidenceAssessment(BaseModel):
    """A subject-bound, revision-specific assessment of one observation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    observation_id: str = Field(min_length=1, max_length=256)
    stance: Literal["supports", "counters", "uncertain"]
    basis: Literal["direct", "indirect", "unknown"] = "unknown"
    freshness: Literal["current", "stale", "unknown"] = "unknown"
    reason: str = Field(min_length=1, max_length=2_000)

    @field_validator("observation_id", "reason")
    @classmethod
    def reject_blank_evidence_fields(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("claim evidence fields cannot be blank")
        return value


@dataclass(frozen=True)
class ClaimRecord:
    claim_id: str
    subject_id: str
    proposition: str
    proposition_hash: str
    confidence: float
    status: str
    state_hash: str
    current_revision: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ClaimEvidenceRecord:
    claim_id: str
    revision_id: str
    revision_number: int
    observation_id: str
    stance: str
    basis: str
    freshness: str
    reason: str
    source_id: str
    canonical_url: str
    content_hash: str
    observation_status: str
    fetched_at: str


@dataclass(frozen=True)
class ClaimEvidenceSummary:
    claim_id: str
    current_revision: int
    evidence: tuple[ClaimEvidenceRecord, ...]
    independent_origin_count: int
    duplicate_content_groups: tuple[tuple[str, ...], ...]
    stale_observation_ids: tuple[str, ...]
    incomplete_assessment_observation_ids: tuple[str, ...]


class PredictionProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    statement: str = Field(min_length=1, max_length=20_000)
    probability: float = Field(ge=0, le=1)
    target_at: str = Field(min_length=1, max_length=64)
    resolution_criteria: str = Field(min_length=1, max_length=10_000)

    @field_validator("statement", "target_at", "resolution_criteria")
    @classmethod
    def reject_blank_prediction(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prediction fields cannot be blank")
        return value


@dataclass(frozen=True)
class PredictionRecord:
    prediction_id: str
    subject_id: str
    statement: str
    probability: float
    target_at: str
    resolution_criteria: str
    status: str
    outcome: bool | None
    brier_score: float | None
    state_hash: str
    created_at: str
    resolved_at: str | None


@dataclass(frozen=True)
class GenesisRunRecord:
    run_id: str
    subject_id: str
    status: str
    minimum_cycles: int
    completed_cycles: int
    sleep_reference: str | None
    state_hash: str
    version: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class GenesisCycleRecord:
    cycle_id: str
    run_id: str
    cycle_number: int
    observation_ids: tuple[str, ...]
    appraisal_ids: tuple[str, ...]
    prediction_ids: tuple[str, ...]
    goal_ids: tuple[str, ...]
    summary: str
    state_hash: str
    created_at: str
