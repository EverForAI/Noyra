"""Conservative cycle-result categories; paid outcomes stay in the model ledger."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from noyra.core.workflow_results import EXPLICIT_WAIT_RESULTS, WAIT_SUFFIXES
from noyra.core.workflow_results import cycle_result_kind as cycle_result_kind


def cycle_result_outcome(result: str) -> Literal["stagnant", "failed", "unknown"]:
    kind = cycle_result_kind(result)
    # Preserve the historical outcome vocabulary and profile formula.
    # Stagnant means this turn supplied no verified progress, including waits;
    # it does not assert an unknown paid call or failed provider request.
    if kind in {"waiting", "no_change"}:
        return "stagnant"
    return "failed" if kind == "failed" else "unknown"


# Use only the same source-controlled codes as cycle_result_kind, never row data.
# Stored outcome/attempt counters retain their original operational meaning.
_EXPLICIT_WAITS_SQL = ",".join(f"'{code}'" for code in sorted(EXPLICIT_WAIT_RESULTS))
QUALITY_SQL = (
    "outcome IN ('productive','failed','stagnant') AND "
    f"rationale_code NOT IN ({_EXPLICIT_WAITS_SQL}) AND "
    + " AND ".join(f"rationale_code NOT GLOB '*_{suffix}'" for suffix in WAIT_SUFFIXES)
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
