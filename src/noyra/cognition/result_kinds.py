"""Conservative cycle-result categories; paid outcomes stay in the model ledger."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

ResultKind = Literal["waiting", "no_change", "failed", "unverified"]

# Match complete suffixes, never arbitrary substrings. These are operational
# results, not provider outcomes or authorization to create another request.
WAIT_SUFFIXES = (
    "waiting_reconciliation",
    "waiting",
    "waited",
    "wait",
    "in_progress",
    "target_not_due",
    "context_changed",
    "context_unavailable",
    "budget_exhausted",
    "daily_retry_limit",
    "cooldown",
)
NO_CHANGE_SUFFIXES = ("no_change", "unchanged", "no_results", "replayed", "target_expired")
FAILURE_SUFFIXES = ("model_failed", "failed", "rejected", "target_missing", "target_invalid")


def cycle_result_kind(result: str) -> ResultKind:
    if any(result.endswith("_" + suffix) for suffix in WAIT_SUFFIXES):
        return "waiting"
    if any(result.endswith("_" + suffix) for suffix in NO_CHANGE_SUFFIXES):
        return "no_change"
    if any(result.endswith("_" + suffix) for suffix in FAILURE_SUFFIXES):
        return "failed"
    return "unverified"


def cycle_result_outcome(result: str) -> Literal["stagnant", "failed", "unknown"]:
    kind = cycle_result_kind(result)
    # Preserve the historical outcome vocabulary and profile formula.
    # Stagnant means this turn supplied no verified progress, including waits;
    # it does not assert an unknown paid call or failed provider request.
    if kind in {"waiting", "no_change"}:
        return "stagnant"
    return "failed" if kind == "failed" else "unknown"


# Use the same complete-suffix predicate for historical events and new turns.
# Stored outcome/attempt counters retain their original operational meaning.
QUALITY_SQL = "outcome IN ('productive','failed','stagnant') AND " + " AND ".join(
    f"rationale_code NOT GLOB '*_{suffix}'" for suffix in WAIT_SUFFIXES
)


@dataclass(frozen=True)
class TurnReceipt:
    decision_id: str
    result: str
    call_id: str


_decision: ContextVar[str | None] = ContextVar("cognitive_decision", default=None)
_receipt: ContextVar[TurnReceipt | None] = ContextVar("cognitive_receipt", default=None)


@contextmanager
def track_decision(decision_id: str) -> Iterator[None]:
    """Bind the exact business commit to one async task and one dispatch."""
    scope = _decision.set(decision_id)
    token = _receipt.set(None)
    try:
        yield
    finally:
        _receipt.reset(token)
        _decision.reset(scope)


def committed_result(result: str, call_id: str) -> str:
    decision_id = _decision.get()
    if decision_id is not None:
        _receipt.set(TurnReceipt(decision_id, result, call_id))
    return result


def current_receipt() -> tuple[str | None, TurnReceipt | None]:
    return _decision.get(), _receipt.get()
