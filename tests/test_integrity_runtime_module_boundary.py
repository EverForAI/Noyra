from __future__ import annotations

import pickle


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


def test_shared_bounded_reader_is_resolved_from_the_integrity_facade() -> None:
    from noyra.core import integrity, integrity_model_checks

    assert callable(integrity_model_checks._read_bounded_file)
    assert callable(integrity._read_bounded_file)
