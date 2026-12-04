from __future__ import annotations

import base64
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .errors import IntegrityError
from .types import canonical_json, content_hash, strict_json_loads

if TYPE_CHECKING:
    from .integrity import IntegrityContext


def _durable_int(value: object, message: str) -> int:
    # Resolve through the stable integrity facade at call time; this avoids a
    # startup cycle while retaining the shared integer-validation contract.
    from .integrity import _durable_int as durable_int

    return durable_int(value, message)


def _read_bounded_file(
    path: Path,
    context: IntegrityContext,
    *,
    maximum: int,
    oversize_is_corruption: bool = False,
) -> bytes:
    # Keep bounded secret-file reads and instrumentation centralized.
    from .integrity import _read_bounded_file as read_bounded_file

    return read_bounded_file(
        path,
        context,
        maximum=maximum,
        oversize_is_corruption=oversize_is_corruption,
    )


def _check_common_knowledge(context: IntegrityContext) -> Mapping[str, Any]:
    from noyra.knowledge.common import CommonKnowledgePeerInput, CommonKnowledgeStore
    from noyra.knowledge.sync import COMMON_KNOWLEDGE_SYNC_PROTOCOL

    package_rows = context.connection.execute(
        "SELECT DISTINCT p.* FROM common_knowledge_packages p "
        "LEFT JOIN common_knowledge_imports i ON i.package_id = p.package_id "
        "WHERE p.publisher_subject_id = ? OR i.subject_id = ? ORDER BY p.package_id",
        (context.subject_id, context.subject_id),
    )
    trusted_rows = context.connection.execute(
        "SELECT trusted.key_id, trusted.public_key, trusted.status AS key_status, "
        "binding.publisher_subject_id, binding.status AS binding_status "
        "FROM common_knowledge_trusted_keys trusted "
        "JOIN common_knowledge_trusted_publishers binding "
        "ON binding.key_id = trusted.key_id WHERE binding.subject_id = ?",
        (context.subject_id,),
    )
    trusted: dict[tuple[str, str], tuple[str, str, str]] = {}
    for row in trusted_rows:
        trusted[(str(row["key_id"]), str(row["publisher_subject_id"]))] = (
            str(row["public_key"]),
            str(row["key_status"]),
            str(row["binding_status"]),
        )
    trusted_count = len({key_id for key_id, _publisher in trusted})
    global_trusted_keys = {
        str(row["key_id"]): (str(row["public_key"]), str(row["status"]))
        for row in context.connection.execute(
            "SELECT key_id, public_key, status FROM common_knowledge_trusted_keys"
        )
    }
    key_directory = context.layout.root / "secrets" / "common-knowledge"
    own_public_key: str | None = None
    own_key_id: str | None = None
    own_package = context.connection.execute(
        "SELECT 1 FROM common_knowledge_packages WHERE publisher_subject_id = ? LIMIT 1",
        (context.subject_id,),
    ).fetchone()
    if key_directory.is_dir() or own_package is not None:
        raw_key = _read_bounded_file(
            key_directory / "common-knowledge-ed25519.key",
            context,
            maximum=32,
            oversize_is_corruption=True,
        )
        if len(raw_key) != 32:
            raise IntegrityError("common knowledge signing key is invalid")
        private_key = Ed25519PrivateKey.from_private_bytes(raw_key)
        public = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        own_public_key = base64.urlsafe_b64encode(public).decode("ascii")
        own_key_id = content_hash(own_public_key)[:32]
    verified = 0
    package_count = 0
    for row in package_rows:
        package_count += 1
        if not isinstance(row["payload_json"], str):
            raise IntegrityError("common knowledge payload is invalid")
        try:
            payload = strict_json_loads(row["payload_json"])
        except (UnicodeError, ValueError, TypeError) as error:
            raise IntegrityError("common knowledge payload is invalid") from error
        if not isinstance(payload, dict) or content_hash(payload) != row["payload_hash"]:
            raise IntegrityError("common knowledge payload hash mismatch")
        if row["publisher_subject_id"] == context.subject_id:
            if own_public_key is None or own_key_id is None:
                raise IntegrityError("common knowledge signing key is unavailable")
            public_key: str = own_public_key
            if row["key_id"] != own_key_id:
                raise IntegrityError("common knowledge publisher key id mismatch")
        else:
            candidate = trusted.get((str(row["key_id"]), str(row["publisher_subject_id"])))
            if candidate is None:
                global_key = global_trusted_keys.get(str(row["key_id"]))
                if global_key is None:
                    raise IntegrityError("common knowledge trusted key is missing")
                public_key = global_key[0]
            else:
                public_key = candidate[0]
            if content_hash(public_key)[:32] != row["key_id"]:
                raise IntegrityError("common knowledge trusted key id mismatch")
        body = {
            "package_id": row["package_id"],
            "publisher_subject_id": row["publisher_subject_id"],
            "scope": row["scope"],
            "title": row["title"],
            "summary": row["summary"],
            "payload": payload,
            "payload_hash": row["payload_hash"],
            "key_id": row["key_id"],
            "version": _durable_int(row["version"], "common knowledge version is invalid"),
            "created_at": row["created_at"],
        }
        CommonKnowledgeStore._verify(public_key, body, str(row["signature"]))
        verified += 1
    import_rows = context.connection.execute(
        "SELECT i.*, p.*, provenance.provenance_id, provenance.envelope_json, "
        "provenance.envelope_hash, provenance.payload_hash AS provenance_payload_hash, "
        "provenance.signer_key_id, provenance.signature AS provenance_signature "
        "FROM common_knowledge_imports i "
        "JOIN common_knowledge_packages p ON p.package_id = i.package_id "
        "LEFT JOIN common_knowledge_import_provenance provenance "
        "ON provenance.import_id = i.import_id "
        "WHERE i.subject_id = ? ORDER BY i.imported_at, i.import_id",
        (context.subject_id,),
    )
    verified_imports = 0
    unbound_accepted_imports = 0
    for row in import_rows:
        if row["provenance_id"] is None:
            if row["status"] == "accepted":
                raise IntegrityError("accepted common knowledge provenance is missing")
            continue
        if not isinstance(row["payload_json"], str):
            raise IntegrityError("common knowledge payload is invalid")
        payload = strict_json_loads(row["payload_json"])
        expected_envelope = {
            "package_id": row["package_id"],
            "publisher_subject_id": row["publisher_subject_id"],
            "scope": row["scope"],
            "title": row["title"],
            "summary": row["summary"],
            "payload": payload,
            "payload_hash": row["payload_hash"],
            "key_id": row["key_id"],
            "version": _durable_int(row["version"], "common knowledge version is invalid"),
            "created_at": row["created_at"],
            "signature": row["signature"],
        }
        if (
            row["envelope_json"] != canonical_json(expected_envelope)
            or row["envelope_hash"] != content_hash(expected_envelope)
            or row["provenance_payload_hash"] != row["payload_hash"]
            or row["signer_key_id"] != row["key_id"]
            or row["provenance_signature"] != row["signature"]
        ):
            raise IntegrityError("common knowledge import provenance mismatch")
        if row["status"] == "accepted":
            trusted_key = trusted.get((str(row["key_id"]), str(row["publisher_subject_id"])))
            if row["publisher_subject_id"] != context.subject_id:
                if trusted_key is None:
                    global_key = global_trusted_keys.get(str(row["key_id"]))
                    if global_key is None or global_key[1] != "active":
                        raise IntegrityError("accepted common knowledge key is revoked")
                    unbound_accepted_imports += 1
                elif trusted_key[1] != "active" or trusted_key[2] != "active":
                    raise IntegrityError("accepted common knowledge key is revoked")
        verified_imports += 1
    invalid_import = context.connection.execute(
        "SELECT i.import_id FROM common_knowledge_imports i "
        "JOIN common_knowledge_packages p ON p.package_id = i.package_id "
        "WHERE i.subject_id = ? AND i.status = 'accepted' AND p.status != 'published' LIMIT 1",
        (context.subject_id,),
    ).fetchone()
    if invalid_import is not None:
        raise IntegrityError("accepted common knowledge is not published")

    # V41 keeps the synchronization and evaluation workflow as append-only,
    # subject-owned evidence.  Validate every durable hash and signature that
    # is present, while allowing legacy packages to be lazily backfilled by the
    # store on their next publication/discovery operation.
    version_rows = context.connection.execute(
        "SELECT * FROM common_knowledge_versions WHERE subject_id = ? "
        "ORDER BY publisher_subject_id, series_id, package_version, package_id",
        (context.subject_id,),
    )
    verified_versions = 0
    for row in version_rows:
        package = context.connection.execute(
            "SELECT package_id, publisher_subject_id, version, created_at "
            "FROM common_knowledge_packages WHERE package_id = ?",
            (row["package_id"],),
        ).fetchone()
        if package is None:
            raise IntegrityError("common knowledge version package is missing")
        package_version = _durable_int(package["version"], "common knowledge version is invalid")
        version = _durable_int(row["package_version"], "common knowledge version is invalid")
        publisher = str(row["publisher_subject_id"])
        series = str(row["series_id"])
        if (
            not publisher.strip()
            or not series.strip()
            or package["publisher_subject_id"] != publisher
            or package_version != version
            or row["created_at"] != package["created_at"]
        ):
            raise IntegrityError("common knowledge version metadata mismatch")
        predecessor_id = row["predecessor_package_id"]
        if predecessor_id is not None:
            predecessor = context.connection.execute(
                "SELECT publisher_subject_id, series_id, package_version "
                "FROM common_knowledge_versions WHERE subject_id = ? AND package_id = ?",
                (context.subject_id, predecessor_id),
            ).fetchone()
            if (
                predecessor is None
                or predecessor["publisher_subject_id"] != publisher
                or predecessor["series_id"] != series
                or _durable_int(
                    predecessor["package_version"],
                    "common knowledge predecessor version is invalid",
                )
                >= version
            ):
                raise IntegrityError("common knowledge version predecessor is invalid")
        values = {
            "package_id": row["package_id"],
            "subject_id": row["subject_id"],
            "publisher_subject_id": publisher,
            "series_id": series,
            "package_version": version,
            "predecessor_package_id": predecessor_id,
            "created_at": row["created_at"],
        }
        if row["state_hash"] != content_hash(values):
            raise IntegrityError("common knowledge version state hash mismatch")
        verified_versions += 1

    sync_event_rows = context.connection.execute(
        "SELECT * FROM common_knowledge_sync_events WHERE subject_id = ? "
        "ORDER BY sequence, event_id",
        (context.subject_id,),
    )
    verified_sync_events = 0
    expected_sequence = 1
    for row in sync_event_rows:
        sequence = _durable_int(row["sequence"], "common knowledge sync event sequence is invalid")
        if sequence != expected_sequence:
            raise IntegrityError("common knowledge sync event sequence mismatch")
        expected_sequence += 1
        try:
            event_document = strict_json_loads(row["event_json"])
        except (TypeError, ValueError, UnicodeError) as error:
            raise IntegrityError("common knowledge sync event JSON is invalid") from error
        if not isinstance(event_document, dict):
            raise IntegrityError("common knowledge sync event JSON is invalid")
        required_event_fields = {
            "protocol",
            "event_id",
            "publisher_subject_id",
            "sequence",
            "event_type",
            "package_id",
            "series_id",
            "package_version",
            "predecessor_package_id",
            "envelope",
            "envelope_hash",
            "key_id",
            "occurred_at",
        }
        if set(event_document) != required_event_fields:
            raise IntegrityError("common knowledge sync event fields are invalid")
        event_body = {field: event_document[field] for field in required_event_fields}
        if (
            event_document["event_id"] != row["event_id"]
            or event_document["publisher_subject_id"] != row["publisher_subject_id"]
            or event_document["sequence"] != row["sequence"]
            or event_document["event_type"] != row["event_type"]
            or event_document["package_id"] != row["package_id"]
            or event_document["key_id"] != row["key_id"]
            or event_document["occurred_at"] != row["occurred_at"]
            or event_document["protocol"] != COMMON_KNOWLEDGE_SYNC_PROTOCOL
            or event_document["publisher_subject_id"] != context.subject_id
            or content_hash(event_body) != row["event_hash"]
        ):
            raise IntegrityError("common knowledge sync event metadata mismatch")
        if own_public_key is None or own_key_id is None or row["key_id"] != own_key_id:
            raise IntegrityError("common knowledge sync event signing key mismatch")
        envelope = event_document["envelope"]
        if (
            not isinstance(envelope, dict)
            or content_hash(envelope) != event_document["envelope_hash"]
        ):
            raise IntegrityError("common knowledge sync event envelope hash mismatch")
        try:
            _proposal, package_body, _verified_envelope, _envelope_json, _envelope_hash = (
                CommonKnowledgeStore._normalize_envelope(envelope)
            )
        except (TypeError, ValueError, IntegrityError) as error:
            raise IntegrityError("common knowledge sync event envelope is invalid") from error
        package = context.connection.execute(
            "SELECT publisher_subject_id, key_id, version, status FROM common_knowledge_packages "
            "WHERE package_id = ?",
            (row["package_id"],),
        ).fetchone()
        if package is None:
            raise IntegrityError("common knowledge sync event package is missing")
        if (
            package_body["package_id"] != row["package_id"]
            or package_body["publisher_subject_id"] != context.subject_id
            or package_body["key_id"] != row["key_id"]
            or package_body["version"]
            != _durable_int(
                event_document["package_version"],
                "common knowledge sync event version is invalid",
            )
            or package["publisher_subject_id"] != context.subject_id
            or package["key_id"] != row["key_id"]
            or _durable_int(package["version"], "common knowledge package version is invalid")
            != package_body["version"]
        ):
            raise IntegrityError("common knowledge sync event package mismatch")
        predecessor = event_document["predecessor_package_id"]
        if predecessor is not None and not isinstance(predecessor, str):
            raise IntegrityError("common knowledge sync event predecessor is invalid")
        if event_document["event_type"] == "revoked" and package["status"] != "revoked":
            raise IntegrityError("common knowledge revoked event has a live package")
        CommonKnowledgeStore._verify(own_public_key, package_body, str(envelope["signature"]))
        CommonKnowledgeStore._verify(own_public_key, event_body, str(row["signature"]))
        verified_sync_events += 1

    peer_rows = context.connection.execute(
        "SELECT * FROM common_knowledge_peers WHERE subject_id = ? ORDER BY peer_id",
        (context.subject_id,),
    )
    verified_peers = 0
    verified_remote_events = 0
    for peer in peer_rows:
        try:
            peer_input = CommonKnowledgePeerInput(
                label=peer["label"],
                endpoint=peer["endpoint"],
                publisher_subject_id=peer["publisher_subject_id"],
                public_key=peer["public_key"],
                sync_interval_seconds=peer["sync_interval_seconds"],
            )
        except (TypeError, ValueError) as error:
            raise IntegrityError("common knowledge peer configuration is invalid") from error
        if (
            peer["subject_id"] != context.subject_id
            or peer["status"] not in {"active", "disabled"}
            or _durable_int(peer["cursor"], "common knowledge peer cursor is invalid") < 0
            or content_hash(peer_input.public_key)[:32] != peer["key_id"]
            or peer["state_hash"] != content_hash(CommonKnowledgeStore._peer_state_values(peer))
        ):
            raise IntegrityError("common knowledge peer state is invalid")
        trusted_peer_key = trusted.get((str(peer["key_id"]), str(peer["publisher_subject_id"])))
        if trusted_peer_key is None or trusted_peer_key[0] != peer_input.public_key:
            raise IntegrityError("common knowledge peer trusted key is missing")
        remote_rows = context.connection.execute(
            "SELECT * FROM common_knowledge_remote_events WHERE peer_id = ? "
            "AND subject_id = ? ORDER BY sequence, event_id",
            (peer["peer_id"], context.subject_id),
        )
        remote_sequence = 1
        last_remote_sequence: int | None = None
        for remote in remote_rows:
            sequence = _durable_int(
                remote["sequence"], "common knowledge remote event sequence is invalid"
            )
            if sequence != remote_sequence:
                raise IntegrityError("common knowledge remote event sequence mismatch")
            remote_sequence += 1
            last_remote_sequence = sequence
            try:
                remote_document = strict_json_loads(remote["event_json"])
            except (TypeError, ValueError, UnicodeError) as error:
                raise IntegrityError("common knowledge remote event JSON is invalid") from error
            if not isinstance(remote_document, dict):
                raise IntegrityError("common knowledge remote event JSON is invalid")
            if not all(
                field in remote_document
                for field in (
                    "protocol",
                    "event_id",
                    "publisher_subject_id",
                    "sequence",
                    "event_type",
                    "package_id",
                    "series_id",
                    "package_version",
                    "predecessor_package_id",
                    "envelope",
                    "envelope_hash",
                    "key_id",
                    "occurred_at",
                    "event_hash",
                    "signature",
                )
            ):
                raise IntegrityError("common knowledge remote event fields are invalid")
            event_fields = (
                "protocol",
                "event_id",
                "publisher_subject_id",
                "sequence",
                "event_type",
                "package_id",
                "series_id",
                "package_version",
                "predecessor_package_id",
                "envelope",
                "envelope_hash",
                "key_id",
                "occurred_at",
            )
            remote_body = {field: remote_document[field] for field in event_fields}
            if (
                remote_document["event_id"] != remote["event_id"]
                or remote_document["publisher_subject_id"] != remote["publisher_subject_id"]
                or remote_document["sequence"] != remote["sequence"]
                or remote_document["event_type"] != remote["event_type"]
                or remote_document["package_id"] != remote["package_id"]
                or remote_document["event_hash"] != remote["event_hash"]
                or remote_document["signature"] != remote["signature"]
                or remote_document["publisher_subject_id"] != peer["publisher_subject_id"]
                or remote_document["key_id"] != peer["key_id"]
                or remote["publisher_subject_id"] != peer["publisher_subject_id"]
                or remote["subject_id"] != context.subject_id
                or content_hash(remote_body) != remote["event_hash"]
            ):
                raise IntegrityError("common knowledge remote event metadata mismatch")
            envelope = remote_document["envelope"]
            if (
                not isinstance(envelope, dict)
                or content_hash(envelope) != remote_document["envelope_hash"]
            ):
                raise IntegrityError("common knowledge remote event envelope hash mismatch")
            try:
                _proposal, package_body, _verified_envelope, _envelope_json, _envelope_hash = (
                    CommonKnowledgeStore._normalize_envelope(envelope)
                )
            except (TypeError, ValueError, IntegrityError) as error:
                raise IntegrityError("common knowledge remote event envelope is invalid") from error
            if (
                package_body["package_id"] != remote["package_id"]
                or package_body["publisher_subject_id"] != peer["publisher_subject_id"]
                or package_body["key_id"] != peer["key_id"]
                or package_body["version"]
                != _durable_int(
                    remote_document["package_version"],
                    "common knowledge remote event version is invalid",
                )
            ):
                raise IntegrityError("common knowledge remote event package mismatch")
            package = context.connection.execute(
                "SELECT publisher_subject_id, key_id, version FROM common_knowledge_packages "
                "WHERE package_id = ?",
                (remote["package_id"],),
            ).fetchone()
            if package is None or package["publisher_subject_id"] != peer["publisher_subject_id"]:
                raise IntegrityError("common knowledge remote event package is missing")
            CommonKnowledgeStore._verify(
                peer_input.public_key, package_body, str(envelope["signature"])
            )
            CommonKnowledgeStore._verify(
                peer_input.public_key, remote_body, str(remote_document["signature"])
            )
            verified_remote_events += 1
        if (
            last_remote_sequence is not None
            and _durable_int(peer["cursor"], "common knowledge peer cursor is invalid")
            < last_remote_sequence
        ):
            raise IntegrityError("common knowledge peer cursor is behind remote events")
        verified_peers += 1

    sync_run_rows = context.connection.execute(
        "SELECT * FROM common_knowledge_sync_runs WHERE subject_id = ? "
        "ORDER BY occurred_at, sync_id",
        (context.subject_id,),
    )
    verified_sync_runs = 0
    for run in sync_run_rows:
        peer = context.connection.execute(
            "SELECT 1 FROM common_knowledge_peers WHERE peer_id = ? AND subject_id = ?",
            (run["peer_id"], context.subject_id),
        ).fetchone()
        if peer is None:
            raise IntegrityError("common knowledge sync run peer is missing")
        cursor_before = _durable_int(
            run["cursor_before"], "common knowledge sync run cursor is invalid"
        )
        cursor_after = _durable_int(
            run["cursor_after"], "common knowledge sync run cursor is invalid"
        )
        discovered = _durable_int(run["discovered"], "common knowledge sync run count is invalid")
        imported_count = _durable_int(run["imported"], "common knowledge sync run count is invalid")
        revoked_count = _durable_int(run["revoked"], "common knowledge sync run count is invalid")
        if (
            cursor_before < 0
            or cursor_after < cursor_before
            or imported_count + revoked_count > discovered
            or run["outcome"] not in {"succeeded", "partial", "unchanged", "failed"}
            or (run["outcome"] != "failed" and run["error_code"] is not None)
            or (run["outcome"] == "failed" and not str(run["error_code"] or "").strip())
        ):
            raise IntegrityError("common knowledge sync run metadata is invalid")
        values = {
            "sync_id": run["sync_id"],
            "peer_id": run["peer_id"],
            "subject_id": run["subject_id"],
            "outcome": run["outcome"],
            "cursor_before": cursor_before,
            "cursor_after": cursor_after,
            "discovered": discovered,
            "imported": imported_count,
            "revoked": revoked_count,
            "error_code": run["error_code"],
            "occurred_at": run["occurred_at"],
        }
        if run["state_hash"] != content_hash(values):
            raise IntegrityError("common knowledge sync run state hash mismatch")
        verified_sync_runs += 1

    evaluation_rows = context.connection.execute(
        "SELECT * FROM common_knowledge_evaluation_events WHERE subject_id = ? "
        "ORDER BY evaluation_id, sequence",
        (context.subject_id,),
    )
    evaluations: dict[str, list[Any]] = {}
    verified_evaluation_events = 0
    for event in evaluation_rows:
        package = context.connection.execute(
            "SELECT 1 FROM common_knowledge_imports WHERE package_id = ? AND subject_id = ?",
            (event["package_id"], context.subject_id),
        ).fetchone()
        if package is None:
            raise IntegrityError("common knowledge evaluation import is missing")
        sequence = _durable_int(
            event["sequence"], "common knowledge evaluation sequence is invalid"
        )
        if sequence not in {1, 2} or event["status"] not in {"requested", "accepted", "rejected"}:
            raise IntegrityError("common knowledge evaluation metadata is invalid")
        values = {
            "evaluation_event_id": event["evaluation_event_id"],
            "evaluation_id": event["evaluation_id"],
            "package_id": event["package_id"],
            "subject_id": event["subject_id"],
            "sequence": sequence,
            "status": event["status"],
            "envelope_hash": event["envelope_hash"],
            "reason": event["reason"],
            "occurred_at": event["occurred_at"],
        }
        if event["state_hash"] != content_hash(values) or not str(event["reason"]).strip():
            raise IntegrityError("common knowledge evaluation state hash mismatch")
        provenance = context.connection.execute(
            "SELECT envelope_hash FROM common_knowledge_import_provenance "
            "WHERE package_id = ? AND subject_id = ?",
            (event["package_id"], context.subject_id),
        ).fetchone()
        if provenance is None or provenance["envelope_hash"] != event["envelope_hash"]:
            raise IntegrityError("common knowledge evaluation provenance mismatch")
        evaluations.setdefault(str(event["evaluation_id"]), []).append(event)
        verified_evaluation_events += 1
    for _evaluation_id, events in evaluations.items():
        if len(events) not in {1, 2} or int(events[0]["sequence"]) != 1:
            raise IntegrityError("common knowledge evaluation sequence mismatch")
        if events[0]["status"] != "requested":
            raise IntegrityError("common knowledge evaluation request is invalid")
        if len(events) == 2:
            if int(events[1]["sequence"]) != 2 or events[1]["status"] not in {
                "accepted",
                "rejected",
            }:
                raise IntegrityError("common knowledge evaluation terminal event is invalid")
            if events[1]["package_id"] != events[0]["package_id"]:
                raise IntegrityError("common knowledge evaluation package changed")

    return {
        "packages": package_count,
        "verified_signatures": verified,
        "verified_import_provenance": verified_imports,
        "trusted_keys": trusted_count,
        "unbound_accepted_imports": unbound_accepted_imports,
        "verified_versions": verified_versions,
        "verified_sync_events": verified_sync_events,
        "verified_peers": verified_peers,
        "verified_remote_events": verified_remote_events,
        "verified_sync_runs": verified_sync_runs,
        "verified_evaluation_events": verified_evaluation_events,
    }
