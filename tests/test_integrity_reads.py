from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.integrity_contracts import (
    IntegrityAuditLimits,
    IntegrityContext,
    _BudgetedConnection,
    _IntegrityBudget,
    _IntegrityBudgetExceeded,
)
from noyra.core.integrity_reads import _durable_int, _read_bounded_file, _required_row
from noyra.core.storage import StorageLayout


@pytest.fixture
def read_context(tmp_path: Path) -> Iterator[IntegrityContext]:
    def checkpoint() -> None:
        pass

    limits = IntegrityAuditLimits(max_bytes_per_check=6, max_value_bytes=4)
    budget = _IntegrityBudget(limits, checkpoint)
    path = tmp_path / "fixture.db"
    with closing(sqlite3.connect(path)) as connection:
        database = Database(path, initialize=False)
        yield IntegrityContext(
            database=database,
            connection=_BudgetedConnection(connection, budget, checkpoint),
            source_database=database,
            subject_id="fixture",
            layout=StorageLayout.create(tmp_path),
            limits=limits,
            budget=budget,
            checkpoint=checkpoint,
        )


def test_required_row_distinguishes_sql_null_from_missing_row(
    read_context: IntegrityContext,
) -> None:
    assert _required_row(read_context.connection.execute("SELECT NULL")) == (None,)
    with pytest.raises(IntegrityError, match="integrity query returned no row"):
        _required_row(read_context.connection.execute("SELECT NULL WHERE 0"))
    assert read_context.budget.rows == 1


@pytest.mark.parametrize("value", [7, " 7 ", 7.0])
def test_durable_int_accepts_exact_sqlite_integers(value: object) -> None:
    assert _durable_int(value, "invalid value") == 7


@pytest.mark.parametrize(
    ("value", "cause"), [(True, ValueError), (7.5, ValueError), (None, TypeError)]
)
def test_durable_int_wraps_invalid_sqlite_values(value: object, cause: type[Exception]) -> None:
    with pytest.raises(IntegrityError, match="invalid value") as exc:
        _durable_int(value, "invalid value")
    assert isinstance(exc.value.__cause__, cause)


def test_aggregate_read_budget_takes_priority_over_corruption_for_large_file(
    read_context: IntegrityContext, tmp_path: Path
) -> None:
    path = tmp_path / "payload"
    path.write_bytes(b"abcd")
    assert _read_bounded_file(path, read_context) == b"abcd"

    with pytest.raises(_IntegrityBudgetExceeded) as exc:
        _read_bounded_file(path, read_context, oversize_is_corruption=True)
    assert exc.value.reason_code == "byte_limit"
    assert read_context.budget.external_bytes == 4
    assert read_context.budget.files == 2

    path.write_bytes(b"ef")
    assert _read_bounded_file(path, read_context) == b"ef"
    assert read_context.budget.external_bytes == 6

    with pytest.raises(_IntegrityBudgetExceeded) as exc:
        _read_bounded_file(tmp_path / "missing", read_context)
    assert exc.value.reason_code == "byte_limit"
    assert read_context.budget.files == 3
