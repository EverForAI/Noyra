from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .errors import IntegrityError
from .integrity_archive import _archive_budget_checkpoint
from .integrity_provenance import _provenance_hash, _provenance_text
from .secret_cleanup import SecretCleanupQueue
from .types import strict_int, strict_json_loads

if TYPE_CHECKING:
    from .integrity import IntegrityContext


def _read_bounded_file(
    path: Path,
    context: IntegrityContext,
) -> bytes:
    # The same bounded reader is shared with the model, embedding, and
    # common-knowledge auditors; keep its budget/error semantics centralized.
    from .integrity import _read_bounded_file as read_bounded_file

    return read_bounded_file(path, context)


def _check_secret_file_intents(context: IntegrityContext) -> Mapping[str, Any]:
    """Verify the durable secret journal's ownership and state contract."""
    specs = {
        "transport": ("interaction_transports", "transport_id", "secret_reference", "revoked"),
        "search": ("search_provider_configs", "config_id", "key_reference", "revoked"),
        "cognitive": ("cognitive_resource_keys", "key_id", "key_reference", "revoked"),
        "embedding": ("embedding_resources", "config_id", "__derived__", "revoked"),
    }
    rows = context.connection.execute(
        "SELECT * FROM secret_file_intents ORDER BY subject_id, intent_id"
    )
    subject_count = 0
    intent_reference_owners: dict[str, tuple[str, str, str]] = {}
    for row in rows:
        _archive_budget_checkpoint(context)
        intent_id = _provenance_text(row["intent_id"], "secret intent ID")
        subject_id = _provenance_text(row["subject_id"], "secret intent subject ID")
        resource_type = row["resource_type"]
        if resource_type not in specs:
            raise IntegrityError(f"secret intent resource type is invalid: {intent_id}")
        resource_id = _provenance_text(row["resource_id"], "secret intent resource ID")
        reference = row["secret_reference"]
        if not isinstance(reference, str):
            raise IntegrityError(f"secret intent reference is invalid: {intent_id}")
        try:
            SecretCleanupQueue._validate_intent_key(resource_type, resource_id, reference)
        except (TypeError, ValueError) as error:
            raise IntegrityError(f"secret intent reference is invalid: {intent_id}") from error
        intent_owner = (subject_id, str(resource_type), resource_id)
        prior_intent_owner = intent_reference_owners.setdefault(reference, intent_owner)
        if prior_intent_owner != intent_owner:
            raise IntegrityError(f"secret intent reference aliases another intent: {intent_id}")
        operation = row["operation"]
        state = row["state"]
        if operation not in {"create", "delete"} or state not in {
            "prepared",
            "file_ready",
            "committed",
            "pending",
            "failed",
            "removed",
        }:
            raise IntegrityError(f"secret intent operation or state is invalid: {intent_id}")
        if operation == "create" and state == "pending":
            raise IntegrityError(f"create secret intent state is invalid: {intent_id}")
        if operation == "delete" and state in {"file_ready", "committed"}:
            raise IntegrityError(f"delete secret intent state is invalid: {intent_id}")
        fingerprint = row["fingerprint"]
        if fingerprint is not None:
            _provenance_hash(fingerprint, "secret intent fingerprint")
        table, id_column, reference_column, revoked_status = specs[resource_type]
        resource = context.connection.execute(
            f"SELECT subject_id, status, "
            f"{reference_column if reference_column != '__derived__' else id_column} AS ref_value "
            f"FROM {table} WHERE {id_column} = ?",
            (resource_id,),
        ).fetchone()
        if resource is not None and resource["subject_id"] != subject_id:
            raise IntegrityError(f"secret intent crosses subject boundary: {intent_id}")
        expected_reference = (
            f"{resource_id}.key"
            if reference_column == "__derived__"
            else (None if resource is None else resource["ref_value"])
        )
        if resource is not None and expected_reference != reference:
            raise IntegrityError(f"secret intent resource reference mismatch: {intent_id}")
        owner_queries = (
            (
                "transport",
                "SELECT transport_id AS resource_id, subject_id, status "
                "FROM interaction_transports WHERE secret_reference = ?",
            ),
            (
                "search",
                "SELECT config_id AS resource_id, subject_id, status "
                "FROM search_provider_configs WHERE key_reference = ?",
            ),
            (
                "cognitive",
                "SELECT key_id AS resource_id, subject_id, status "
                "FROM cognitive_resource_keys WHERE key_reference = ?",
            ),
            (
                "embedding",
                "SELECT config_id AS resource_id, subject_id, status "
                "FROM embedding_resources WHERE config_id || '.key' = ?",
            ),
        )
        for owner_type, owner_query in owner_queries:
            owner_rows = context.connection.execute(owner_query, (reference,))
            for owner in owner_rows:
                if (
                    owner_type != resource_type
                    or str(owner["resource_id"]) != resource_id
                    or str(owner["subject_id"]) != subject_id
                ):
                    raise IntegrityError(
                        f"secret intent reference aliases another resource: {intent_id}"
                    )
        if operation == "delete" and resource is not None and resource["status"] != revoked_status:
            raise IntegrityError(f"delete intent targets active resource: {intent_id}")
        if operation == "create" and state == "committed" and resource is None:
            raise IntegrityError(f"committed create intent has no resource: {intent_id}")
        if operation == "create" and state == "removed" and resource is not None:
            # Revocation retains the durable resource for audit history. Startup
            # reconciliation closes its create intent after deleting the secret.
            # Accept that terminal state only with the matching completed delete.
            deleted = context.connection.execute(
                "SELECT 1 FROM secret_file_intents WHERE subject_id = ? "
                "AND resource_type = ? AND resource_id = ? AND secret_reference = ? "
                "AND operation = 'delete' AND state = 'removed'",
                (subject_id, resource_type, resource_id, reference),
            ).fetchone()
            if resource["status"] != revoked_status or deleted is None:
                raise IntegrityError(f"removed create intent has a resource: {intent_id}")
        if subject_id == context.subject_id:
            subject_count += 1
    return {"secret_file_intents": subject_count}


def _check_transport(context: IntegrityContext) -> Mapping[str, Any]:
    from noyra.interaction.transport import (
        DeliveryDispatcher,
        TransportChannel,
        TransportInput,
        TransportStore,
    )

    intent_details = _check_secret_file_intents(context)

    store = object.__new__(TransportStore)
    store.database = context.database
    store.secret_dir = (context.layout.root / "secrets" / "transports").resolve()
    rows = context.connection.execute(
        "SELECT * FROM interaction_transports WHERE subject_id = ? ORDER BY channel, label",
        (context.subject_id,),
    )
    transport_count = 0
    for row in rows:
        transport_count += 1
        try:
            store._record(row)
        except IntegrityError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise IntegrityError("transport durable state is invalid") from error
        if row["status"] == "revoked":
            continue
        reference = row["secret_reference"]
        transport_id = str(row["transport_id"])
        channel = str(row["channel"])
        if not isinstance(reference, str) or reference != f"{transport_id}.json":
            raise IntegrityError(
                f"transport secret reference is invalid: {transport_id} ({channel})"
            )
        try:
            secret_path = store._secret_path(reference)
        except ValueError as error:
            raise IntegrityError("transport secret reference is invalid") from error
        raw = _read_bounded_file(secret_path, context)
        try:
            payload = strict_json_loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, TypeError) as error:
            raise IntegrityError("transport secret payload is invalid") from error
        endpoint = payload.get("endpoint") if isinstance(payload, dict) else None
        credentials = payload.get("credentials") if isinstance(payload, dict) else None
        if not isinstance(endpoint, str) or not isinstance(credentials, dict):
            raise IntegrityError("transport secret payload is invalid")
        if any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in credentials.items()
        ):
            raise IntegrityError("transport secret credentials are invalid")
        if row["endpoint_contract"] == "legacy_origin":
            try:
                legacy_origin = TransportStore._legacy_endpoint_origin(endpoint, channel)
            except (TypeError, ValueError) as error:
                raise IntegrityError(
                    f"legacy transport secret endpoint is invalid: {transport_id} ({channel})"
                ) from error
            if not isinstance(row["endpoint"], str) or legacy_origin != row["endpoint"]:
                raise IntegrityError(
                    f"legacy transport secret endpoint origin mismatch: {transport_id} ({channel})"
                )
            # Current policy incompatibilities are recoverable at the
            # post-integrity migration boundary, where this single transport
            # is atomically revoked and its secret is scheduled for deletion.
            continue
        try:
            normalized_endpoint = TransportInput.normalize_endpoint(endpoint)
            TransportInput(
                channel=cast(TransportChannel, str(row["channel"])),
                label="integrity endpoint validation",
                endpoint=normalized_endpoint,
            )
        except ValueError as error:
            raise IntegrityError("transport secret endpoint is invalid") from error
        if not TransportStore._endpoint_matches_durable(
            str(row["endpoint"]),
            normalized_endpoint,
            str(row["endpoint_contract"]),
            row["endpoint_digest"],
        ):
            raise IntegrityError("transport secret endpoint does not match durable state")
    deliveries = context.connection.execute(
        "SELECT d.*, i.subject_id AS interaction_subject_id, "
        "t.subject_id AS transport_subject_id FROM interaction_deliveries d "
        "LEFT JOIN interactions i ON i.interaction_id = d.interaction_id "
        "LEFT JOIN interaction_transports t ON t.transport_id = d.transport_id "
        "WHERE d.subject_id = ? ORDER BY d.created_at, d.delivery_id",
        (context.subject_id,),
    )
    delivery_states = {"queued", "sending", "delivered", "failed", "unknown", "cancelled"}
    delivery_count = 0
    for delivery in deliveries:
        delivery_count += 1
        try:
            attempts = strict_int(delivery["attempts"])
        except (TypeError, ValueError) as error:
            raise IntegrityError(
                f"transport delivery attempts are invalid: {delivery['delivery_id']}"
            ) from error
        if (
            attempts < 0
            or delivery["status"] not in delivery_states
            or delivery["interaction_subject_id"] != context.subject_id
            or delivery["transport_subject_id"] != context.subject_id
            or any(
                not isinstance(delivery[field], str) or not delivery[field]
                for field in (
                    "delivery_id",
                    "interaction_id",
                    "transport_id",
                    "idempotency_key",
                    "created_at",
                    "updated_at",
                )
            )
        ):
            raise IntegrityError(
                f"transport delivery durable state is invalid: {delivery['delivery_id']}"
            )
    reconciliations = context.connection.execute(
        "SELECT r.*, d.status AS delivery_status, d.subject_id AS delivery_subject_id "
        "FROM interaction_delivery_reconciliations r "
        "LEFT JOIN interaction_deliveries d ON d.delivery_id = r.delivery_id "
        "WHERE r.subject_id = ? OR d.subject_id = ? ORDER BY r.delivery_id, r.sequence",
        (context.subject_id, context.subject_id),
    )
    sequences: dict[str, int] = {}
    terminal: set[str] = set()
    reconciliation_count = 0
    for row in reconciliations:
        reconciliation_count += 1
        record = DeliveryDispatcher._reconciliation_record(row)
        if (
            record.subject_id != context.subject_id
            or row["delivery_subject_id"] != context.subject_id
            or row["delivery_status"] != "unknown"
        ):
            raise IntegrityError("delivery reconciliation ownership or baseline is invalid")
        expected_sequence = sequences.get(record.delivery_id, 0) + 1
        if record.sequence != expected_sequence or record.delivery_id in terminal:
            raise IntegrityError("delivery reconciliation sequence is invalid")
        sequences[record.delivery_id] = record.sequence
        if record.outcome in {"delivered", "failed", "cancelled"}:
            terminal.add(record.delivery_id)
    return {
        **intent_details,
        "interaction_transports": transport_count,
        "interaction_deliveries": delivery_count,
        "interaction_delivery_reconciliations": reconciliation_count,
    }
