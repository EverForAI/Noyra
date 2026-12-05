from __future__ import annotations

from collections.abc import Callable

import pytest

from noyra.core import evidence_schema


@pytest.mark.parametrize(
    ("catalog_name", "migration"),
    [
        ("TABLES_V80", evidence_schema.migration_v80),
        ("ROUTE_TABLES_V92", evidence_schema.migration_v92),
    ],
)
@pytest.mark.parametrize(
    "catalog",
    [(), ["sample_table"], ("bad table",), ("sample_table", "Sample_Table")],
)
def test_evidence_migrations_reject_invalid_table_catalogs(
    monkeypatch: pytest.MonkeyPatch,
    catalog_name: str,
    migration: Callable[[], str],
    catalog: object,
) -> None:
    monkeypatch.setattr(evidence_schema, catalog_name, catalog)

    with pytest.raises(ValueError, match="evidence migration table catalog is invalid"):
        migration()


@pytest.mark.parametrize(
    ("table", "prefix"),
    [("bad table", "NEW"), ("waiting_cognitive_tasks", "payload")],
)
def test_route_owner_rejects_invalid_selector(table: str, prefix: str) -> None:
    with pytest.raises(ValueError, match="route evidence SQL selector is invalid"):
        evidence_schema._route_owner(table, prefix)
