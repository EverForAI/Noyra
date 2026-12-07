"""Shared validation and budgeted reads for integrity checkers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .errors import IntegrityError
from .integrity_contracts import IntegrityContext, _BudgetedCursor, _IntegrityBudgetExceeded
from .types import strict_int


def _required_row(cursor: _BudgetedCursor) -> Any:
    row = cursor.fetchone()
    if row is None:
        raise IntegrityError("integrity query returned no row")
    return row


def _durable_int(value: object, message: str) -> int:
    try:
        return strict_int(value)
    except (TypeError, ValueError) as error:
        raise IntegrityError(message) from error


def _read_bounded_file(
    path: Path,
    context: IntegrityContext,
    *,
    maximum: int | None = None,
    oversize_is_corruption: bool = False,
) -> bytes:
    context.checkpoint()
    value_limit = context.limits.max_value_bytes
    if maximum is not None:
        value_limit = min(value_limit, max(1, maximum))
    remaining = context.limits.max_bytes_per_check - context.budget.external_bytes
    if remaining <= 0:
        raise _IntegrityBudgetExceeded("byte_limit")
    read_limit = min(value_limit, remaining)
    context.budget.consume_file_entry()
    with path.open("rb") as stream:
        raw = stream.read(read_limit + 1)
    if len(raw) > read_limit:
        if read_limit < value_limit:
            raise _IntegrityBudgetExceeded("byte_limit")
        if oversize_is_corruption:
            raise IntegrityError("integrity secret file has an invalid size")
        raise _IntegrityBudgetExceeded("value_byte_limit")
    context.budget.consume_bytes(len(raw))
    return raw
