from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from noyra.core import SubjectKernel
from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash
from noyra.knowledge import CommonKnowledgeProposal, CommonKnowledgeStore
from noyra.knowledge import common as common_module


def make_store(root: Path, subject_id: str) -> tuple[SubjectKernel, CommonKnowledgeStore]:
    kernel = SubjectKernel(
        root / "noyra.sqlite3",
        subject_id,
        content_hash({"seed": subject_id}),
    )
    return kernel, CommonKnowledgeStore(kernel.database, subject_id, root / "secrets")


def test_private_key_is_written_without_windows_newline_translation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_key = bytes(range(31)) + b"\n"

    class FixedPrivateKeyFactory:
        @staticmethod
        def generate() -> Ed25519PrivateKey:
            return Ed25519PrivateKey.from_private_bytes(raw_key)

        @staticmethod
        def from_private_bytes(raw: bytes) -> Ed25519PrivateKey:
            return Ed25519PrivateKey.from_private_bytes(raw)

    monkeypatch.setattr(common_module, "Ed25519PrivateKey", FixedPrivateKeyFactory)
    kernel, _store = make_store(tmp_path, "Noyra-knowledge-binary-key")
    try:
        key_path = tmp_path / "secrets" / "common-knowledge-ed25519.key"
        assert key_path.read_bytes() == raw_key
        CommonKnowledgeStore(kernel.database, kernel.subject_id, tmp_path / "secrets")
    finally:
        kernel.close()


def test_signed_common_knowledge_is_quarantined_before_subject_acceptance() -> None:
    with (
        tempfile.TemporaryDirectory() as publisher_dir,
        tempfile.TemporaryDirectory() as reader_dir,
    ):
        _, publisher = make_store(Path(publisher_dir), "Noyra-knowledge-publisher")
        reader_kernel, reader = make_store(Path(reader_dir), "Noyra-knowledge-reader")
        with reader_kernel.database.connection() as connection:
            identity_before = dict(
                connection.execute(
                    "SELECT personal_name, identity_status FROM subject_identity "
                    "WHERE subject_id = ?",
                    (reader_kernel.subject_id,),
                ).fetchone()
            )
        package = publisher.publish(
            CommonKnowledgeProposal(
                scope="pitfall",
                title="Avoid retrying ambiguous deliveries",
                summary="An unknown result can already have reached the remote service.",
                payload={
                    "symptom": "network response was lost",
                    "cause": "the provider outcome cannot be proven",
                    "avoidance": "quarantine and reconcile before retry",
                    "environment": "external messaging",
                    "tags": ["idempotency", "delivery"],
                },
            )
        )
        envelope = publisher.export_package(package.package_id)
        reader.trust_key(
            publisher.public_key,
            publisher_subject_id=publisher.subject_id,
            label="test publisher",
            actor="operator",
        )
        imported = reader.import_package(envelope)
        assert imported.package_id == package.package_id
        assert reader.usable() == []
        assert reader.review_queue(limit=1)[0]["import_status"] == "quarantined"
        reader.accept(
            package.package_id,
            reason="validated against local delivery evidence",
            actor="subject",
        )
        assert reader.usable(scope="pitfall")[0].title == package.title
        with patch.object(reader, "usable", wraps=reader.usable) as usable:
            self_advice = reader.advisories(scope="pitfall", limit=1)
            usable.assert_called_once_with(scope="pitfall", limit=1)
            assert [item.package_id for item in self_advice] == [package.package_id]
        with reader_kernel.database.connection() as connection:
            identity = connection.execute(
                "SELECT personal_name, identity_status FROM subject_identity WHERE subject_id = ?",
                (reader_kernel.subject_id,),
            ).fetchone()
        assert dict(identity) == identity_before
        publisher.revoke(package.package_id, reason="superseded by a newer procedure")
        assert publisher.get(package.package_id).status == "revoked"


def test_common_knowledge_rejects_private_state_and_tampered_signatures() -> None:
    with (
        tempfile.TemporaryDirectory() as publisher_dir,
        tempfile.TemporaryDirectory() as reader_dir,
    ):
        _, publisher = make_store(Path(publisher_dir), "Noyra-knowledge-private")
        _, reader = make_store(Path(reader_dir), "Noyra-knowledge-verifier")
        with pytest.raises(ValueError):
            CommonKnowledgeProposal(
                scope="skill",
                title="Forbidden state",
                summary="This tries to export identity state.",
                payload={"steps": ["overwrite personality goal"]},
            )
        package = publisher.publish(
            CommonKnowledgeProposal(
                scope="protocol",
                title="Bounded retry protocol",
                summary="A provider-neutral reliability procedure.",
                payload={
                    "procedure": ["classify outcome", "reconcile unknown result"],
                    "compatibility": ["http"],
                    "validation": ["one durable delivery record"],
                    "tags": ["reliability"],
                },
            )
        )
        envelope = publisher.export_package(package.package_id)
        reader.trust_key(
            publisher.public_key,
            publisher_subject_id=publisher.subject_id,
            label="test publisher",
            actor="operator",
        )
        envelope["summary"] = "tampered"
        with pytest.raises(IntegrityError):
            reader.import_package(envelope)


def test_trusted_key_is_bound_to_the_signed_publisher_subject() -> None:
    with (
        tempfile.TemporaryDirectory() as publisher_dir,
        tempfile.TemporaryDirectory() as reader_dir,
    ):
        publisher_kernel, publisher = make_store(Path(publisher_dir), "Noyra-binding-publisher")
        reader_kernel, reader = make_store(Path(reader_dir), "Noyra-binding-reader")
        try:
            package = publisher.publish(
                CommonKnowledgeProposal(
                    scope="protocol",
                    title="Publisher-bound protocol",
                    summary="The signing key is authorized for one configured publisher.",
                    payload={
                        "procedure": ["verify the configured source"],
                        "compatibility": ["noyra/v1"],
                        "validation": ["exact subject binding"],
                        "tags": ["trust"],
                    },
                )
            )
            envelope = publisher.export_package(package.package_id)
            reader.trust_key(
                publisher.public_key,
                publisher_subject_id=publisher.subject_id,
                label="bound publisher",
                actor="operator",
            )
            reader.import_package(envelope)

            for claimed_subject in (reader.subject_id, "Noyra-unapproved-publisher"):
                forged = dict(envelope)
                body = {key: value for key, value in envelope.items() if key != "signature"}
                body["package_id"] = package.package_id + "-" + claimed_subject.casefold()
                body["publisher_subject_id"] = claimed_subject
                forged.update(body)
                forged["signature"] = publisher._sign(body)
                with pytest.raises(PermissionError, match="not trusted"):
                    reader.import_package(forged)
                with reader_kernel.database.connection() as connection:
                    assert (
                        connection.execute(
                            "SELECT 1 FROM common_knowledge_packages WHERE package_id=?",
                            (forged["package_id"],),
                        ).fetchone()
                        is None
                    )

            with pytest.raises(PermissionError, match="cannot trust an external key"):
                reader.trust_key(
                    publisher.public_key,
                    publisher_subject_id=reader.subject_id,
                    label="self impersonation",
                    actor="operator",
                )
        finally:
            reader_kernel.close()
            publisher_kernel.close()


def test_advice_scan_budget_does_not_limit_full_verification(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    from unittest.mock import MagicMock

    kernel, reader = make_store(tmp_path, "Noyra-advice-bound")
    rows = [{"package_id": str(i), "created_at": "same"} for i in range(33)]
    conn = MagicMock()

    def execute(query: str, params: tuple[object, ...]) -> MagicMock:
        result = MagicMock()
        if "JOIN common_knowledge_imports" in query:
            result.fetchall.return_value = rows if len(params) == 2 else rows[32:]
        else:
            result.fetchone.return_value = {"package_id": params[0]}
        return result

    conn.execute.side_effect = execute
    with (
        patch.object(reader.database, "connection") as connect,
        patch.object(reader, "_record_from_row", side_effect=lambda row: row),
        patch.object(reader, "_verify_record", return_value=False) as verify,
        caplog.at_level(logging.INFO),
    ):
        connect.return_value.__enter__.return_value = conn
        assert reader.usable(limit=1) == [] and verify.call_count == 32
        assert "scan budget reached" in caplog.text
        verify.reset_mock()
        assert reader.usable() == [] and verify.call_count == 33
    kernel.close()
