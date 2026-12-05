from __future__ import annotations

import pickle
from dataclasses import replace

import pytest


def test_integrity_runtime_controller_import_paths_preserve_class_identity() -> None:
    from noyra.core import IntegrityRuntimeController as package_controller
    from noyra.core import integrity
    from noyra.core.integrity import IntegrityRuntimeController as facade_controller
    from noyra.core.integrity_runtime import IntegrityRuntimeController as runtime_controller

    assert package_controller is facade_controller is runtime_controller
    assert facade_controller.__module__ == "noyra.core.integrity_runtime"
    assert "IntegrityRuntimeController" in dir(integrity)
    assert pickle.loads(pickle.dumps(facade_controller)) is facade_controller


def test_provenance_helpers_remain_available_from_the_integrity_facade() -> None:
    from noyra.core import integrity, integrity_provenance

    assert integrity._provenance_text is integrity_provenance._provenance_text
    assert integrity._verify_management_audit_provenance is (
        integrity_provenance._verify_management_audit_provenance
    )
    assert integrity._WALLET_AUDIT_REFERENCES is integrity_provenance._WALLET_AUDIT_REFERENCES


def test_archive_checkers_remain_available_from_the_integrity_facade() -> None:
    from noyra.core import integrity, integrity_archive

    assert integrity._verify_archive_keyring_revisions is (
        integrity_archive._verify_archive_keyring_revisions
    )
    assert integrity._verify_archive_staging_manifests is (
        integrity_archive._verify_archive_staging_manifests
    )
    assert integrity._archive_budget_checkpoint is integrity_archive._archive_budget_checkpoint
    assert integrity._ARCHIVE_STAGING_KINDS is integrity_archive._ARCHIVE_STAGING_KINDS


def test_common_knowledge_checker_remains_available_from_the_integrity_facade() -> None:
    from noyra.core import integrity, integrity_knowledge

    assert integrity._check_common_knowledge is integrity_knowledge._check_common_knowledge


def test_secret_and_transport_checkers_remain_available_from_the_integrity_facade() -> None:
    from noyra.core import integrity, integrity_secrets

    assert integrity._check_secret_file_intents is integrity_secrets._check_secret_file_intents
    assert integrity._check_transport is integrity_secrets._check_transport
    assert callable(integrity._read_bounded_file)


def test_integrity_registry_import_paths_preserve_class_identity() -> None:
    from noyra.core import IntegrityRegistry as package_registry
    from noyra.core import integrity
    from noyra.core.integrity import IntegrityRegistry as facade_registry
    from noyra.core.integrity_registry import IntegrityRegistry as registry_module_class

    assert package_registry is facade_registry is registry_module_class
    assert facade_registry.__module__ == "noyra.core.integrity_registry"
    assert "IntegrityRegistry" in dir(integrity)


def test_core_database_checkers_remain_available_from_the_integrity_facade() -> None:
    from noyra.core import integrity, integrity_core_checks

    assert integrity._check_schema_contract is integrity_core_checks._check_schema_contract
    assert integrity._check_event_payloads is integrity_core_checks._check_event_payloads
    assert integrity._check_storage_boundary is integrity_core_checks._check_storage_boundary
    assert integrity.os is integrity_core_checks.os


def test_model_checkers_remain_available_from_the_integrity_facade() -> None:
    from noyra.core import integrity, integrity_model_checks

    assert integrity._check_model_ledger is integrity_model_checks._check_model_ledger
    assert integrity._check_model_resources is integrity_model_checks._check_model_resources
    assert integrity._check_embedding_resources is (
        integrity_model_checks._check_embedding_resources
    )


def test_checkers_and_facade_share_read_helpers() -> None:
    from noyra.core import (
        integrity,
        integrity_archive,
        integrity_core_checks,
        integrity_knowledge,
        integrity_model_checks,
        integrity_reads,
        integrity_secrets,
    )

    assert integrity._read_bounded_file is integrity_reads._read_bounded_file
    assert integrity._required_row is integrity_reads._required_row
    assert integrity._durable_int is integrity_reads._durable_int

    for checker in (integrity_knowledge, integrity_model_checks, integrity_secrets):
        assert vars(checker)["_read_bounded_file"] is integrity_reads._read_bounded_file
    for checker in (integrity_archive, integrity_core_checks):
        assert vars(checker)["_required_row"] is integrity_reads._required_row
    for checker in (integrity_archive, integrity_core_checks, integrity_knowledge):
        assert vars(checker)["_durable_int"] is integrity_reads._durable_int


def test_integrity_contract_types_remain_available_and_serializable() -> None:
    from noyra.core import integrity, integrity_contracts
    from noyra.core.integrity import (
        IntegrityAuditLimits as facade_limits,
    )
    from noyra.core.integrity import (
        IntegrityCheckOutcome as facade_outcome,
    )
    from noyra.core.integrity import (
        IntegrityContext as facade_context,
    )
    from noyra.core.integrity_contracts import (
        IntegrityAuditLimits as contracts_limits,
    )
    from noyra.core.integrity_contracts import (
        IntegrityCheckOutcome as contracts_outcome,
    )
    from noyra.core.integrity_contracts import (
        IntegrityContext as contracts_context,
    )

    assert facade_limits is contracts_limits
    assert facade_outcome is contracts_outcome
    assert facade_context is contracts_context
    assert pickle.loads(pickle.dumps(facade_outcome)) is facade_outcome
    instance_pickle = pickle.dumps(facade_outcome(), protocol=0)
    legacy_pickle = instance_pickle.replace(
        b"noyra.core.integrity_contracts", b"noyra.core.integrity"
    )
    assert pickle.loads(legacy_pickle) == facade_outcome()
    assert pickle.loads(pickle.dumps(facade_outcome())) == facade_outcome()
    assert integrity._IntegrityBudgetExceeded is integrity_contracts._IntegrityBudgetExceeded
    assert "IntegrityContext" in dir(integrity)


def test_domain_check_legacy_import_and_pickle_paths() -> None:
    from noyra.core import integrity, integrity_domain_checks

    assert integrity._check_actions is integrity_domain_checks._check_actions
    assert integrity._check_memory_embeddings is integrity_domain_checks._check_memory_embeddings
    assert integrity._check_wallet is integrity_domain_checks._check_wallet
    assert integrity._check_world is integrity_domain_checks._check_world
    assert integrity._check_thought is integrity_domain_checks._check_thought
    assert integrity._blank_subject_instance is integrity_domain_checks._blank_subject_instance

    runner = integrity_domain_checks._check_thought
    runner_pickle = pickle.dumps(runner, protocol=0)
    legacy_pickle = runner_pickle.replace(
        b"noyra.core.integrity_domain_checks\n", b"noyra.core.integrity\n"
    )
    assert legacy_pickle != runner_pickle
    assert pickle.loads(legacy_pickle) is runner


def test_inventory_binds_facade_runners_when_registry_is_constructed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from noyra.core import integrity, integrity_domain_checks, integrity_inventory
    from noyra.core.integrity import IntegrityContext, IntegrityRegistry

    assert integrity._default_checks is integrity_inventory._default_checks
    assert integrity._DEEP_PROFILES is integrity_inventory._DEEP_PROFILES
    assert integrity._STARTUP_PROFILES is integrity_inventory._STARTUP_PROFILES
    baseline = IntegrityRegistry()
    assert baseline.checks == integrity_inventory._default_checks()

    def replacement(_context: IntegrityContext) -> object:
        return None

    monkeypatch.setattr(integrity, "_check_mind", replacement)
    current = IntegrityRegistry()
    original = next(spec for spec in baseline.checks if spec.check_id == "mind.state")
    assert original.runner is integrity_domain_checks._check_mind
    assert current.checks == tuple(
        replace(spec, runner=replacement) if spec is original else spec for spec in baseline.checks
    )


def test_integrity_worker_import_and_pickle_paths() -> None:
    from noyra.core import integrity, integrity_execution

    worker = integrity_execution._run_isolated_registry_worker
    assert integrity._run_isolated_registry_worker is worker
    assert integrity._sqlite_length_limit is integrity_execution._sqlite_length_limit
    assert integrity._mapping_detail is integrity_execution._mapping_detail
    assert integrity._bounded_details is integrity_execution._bounded_details
    assert integrity._report_status is integrity_execution._report_status

    assert pickle.loads(pickle.dumps(worker)) is worker
    legacy_reference = b"cnoyra.core.integrity\n_run_isolated_registry_worker\n."
    assert pickle.loads(legacy_reference) is worker
