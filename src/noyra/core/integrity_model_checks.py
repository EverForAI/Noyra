from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import IntegrityError, PayloadLimitError
from .types import content_hash, strict_json_loads

if TYPE_CHECKING:
    from .integrity import IntegrityContext


def _read_bounded_file(path: Path, context: IntegrityContext) -> bytes:
    # Share the single budgeted secret-file reader used by all integrity domains.
    from .integrity import _read_bounded_file as read_bounded_file

    return read_bounded_file(path, context)


def _check_model_ledger(context: IntegrityContext) -> Mapping[str, Any]:
    from noyra.core.payload_codec import decompress_text
    from noyra.model.ledger import ATTEMPT_STATES, ModelLedger

    calls = context.connection.execute(
        "SELECT * FROM model_calls WHERE subject_id = ?", (context.subject_id,)
    )
    attempts = context.connection.execute(
        "SELECT a.* FROM model_attempts a WHERE a.subject_id = ?", (context.subject_id,)
    )
    call_records: dict[str, Any] = {}
    for row in calls:
        call_id = str(row["call_id"])
        raw_request = row["request_json"]
        if raw_request is not None and not isinstance(raw_request, str):
            raise IntegrityError(f"model request payload is invalid: {call_id}")
        raw_response = row["response_json"]
        if raw_response is not None and not isinstance(raw_response, str):
            raise IntegrityError(f"model response payload is invalid: {call_id}")
        try:
            request_json = decompress_text(raw_request)
            request = strict_json_loads(request_json) if request_json else None
        except (IntegrityError, PayloadLimitError):
            raise
        except (UnicodeError, ValueError, TypeError) as error:
            raise IntegrityError(f"model request payload is invalid: {call_id}") from error
        if request is not None and (
            not isinstance(request, dict) or content_hash(request) != row["request_hash"]
        ):
            raise IntegrityError(f"model request integrity failure: {call_id}")
        try:
            call_record = ModelLedger._call_from_row(row)
        except IntegrityError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise IntegrityError(f"model call durable state is invalid: {call_id}") from error
        call_records[call_id] = call_record
    attempts_by_call: dict[str, list[Any]] = {}
    for row in attempts:
        attempt_id = str(row["attempt_id"])
        if row["status"] not in ATTEMPT_STATES:
            raise IntegrityError("model attempt ownership or status is invalid")
        try:
            attempt_record = ModelLedger._attempt_from_row(row)
        except IntegrityError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise IntegrityError(f"model attempt durable state is invalid: {attempt_id}") from error
        if attempt_record.call_id not in call_records:
            raise IntegrityError("model attempt ownership or status is invalid")
        attempts_by_call.setdefault(attempt_record.call_id, []).append(attempt_record)

    for call_id, call_record in call_records.items():
        call_attempts = sorted(
            attempts_by_call.get(call_id, ()), key=lambda item: item.attempt_number
        )
        numbers = [attempt.attempt_number for attempt in call_attempts]
        if numbers != list(range(1, len(call_attempts) + 1)):
            raise IntegrityError(f"model attempt sequence is invalid: {call_id}")
        active = [
            attempt for attempt in call_attempts if attempt.status in {"authorized", "executing"}
        ]
        if len(active) > 1 or (active and active[0] is not call_attempts[-1]):
            raise IntegrityError(f"model attempt lifecycle is invalid: {call_id}")
        if active and call_record.status != "executing":
            raise IntegrityError(f"model call-attempt state is invalid: {call_id}")
        if call_record.status == "executing" and not call_attempts:
            raise IntegrityError(f"executing model call has no attempt: {call_id}")

    return {
        "model_calls": len(call_records),
        "model_attempts": sum(len(items) for items in attempts_by_call.values()),
    }


def _check_model_resources(context: IntegrityContext) -> object:
    from noyra.model.resource_store import CognitiveResourceStore

    store = object.__new__(CognitiveResourceStore)
    store.database = context.database
    store.secret_dir = (context.layout.root / "secrets" / "models").resolve()
    details = store.verify_integrity(context.subject_id)
    routing_details = store.verify_routing_integrity(context.subject_id)
    rows = context.connection.execute(
        "SELECT * FROM cognitive_resource_keys WHERE subject_id = ? AND status != 'revoked'",
        (context.subject_id,),
    )
    verified_secrets = 0
    for row in rows:
        context.checkpoint()
        try:
            path = store._secret_path(str(row["key_reference"]))
        except ValueError as error:
            raise IntegrityError("model resource secret reference is invalid") from error
        raw = _read_bounded_file(path, context)
        try:
            value = raw.decode("utf-8")
        except UnicodeError as error:
            raise IntegrityError("model resource secret is invalid") from error
        if content_hash({"api_key": value}) != row["key_fingerprint"]:
            raise IntegrityError("model resource secret fingerprint mismatch")
        verified_secrets += 1
    return {**details, **routing_details, "verified_secrets": verified_secrets}


def _check_embedding_resources(context: IntegrityContext) -> Mapping[str, Any]:
    from pydantic import SecretStr

    from noyra.model.embedding import EmbeddingSettings
    from noyra.model.embedding_ledger import EmbeddingLedger
    from noyra.model.embedding_resources import EmbeddingResourceStore

    store = object.__new__(EmbeddingResourceStore)
    store.database = context.database
    store.secret_dir = (context.layout.root / "secrets" / "embedding").resolve()
    rows = context.connection.execute(
        "SELECT * FROM embedding_resources WHERE subject_id = ? "
        "ORDER BY created_at DESC, config_id DESC",
        (context.subject_id,),
    )
    verified_secrets = 0
    resource_count = 0
    for row in rows:
        context.checkpoint()
        record = store._from_row(row)
        resource_count += 1
        if record.status == "revoked":
            continue
        path = store._secret_path(record.config_id)
        raw = _read_bounded_file(path, context)
        try:
            value = raw.decode("utf-8")
        except UnicodeError as error:
            raise IntegrityError("embedding resource secret is invalid") from error
        if content_hash({"api_key": value}) != record.key_fingerprint:
            raise IntegrityError("embedding resource secret fingerprint mismatch")
        settings = EmbeddingSettings(
            base_url=record.base_url,
            model=record.model,
            api_key=SecretStr(value),
            dimensions=record.dimensions,
            observed_dimensions=record.observed_dimensions,
            timeout_seconds=record.timeout_seconds,
            resource_id=record.config_id,
            daily_call_limit=record.daily_call_limit,
            daily_token_limit=record.daily_token_limit,
            daily_cost_limit_microusd=record.daily_cost_limit_microusd,
            input_cost_microusd_per_million=record.input_cost_microusd_per_million,
            circuit_failure_threshold=record.circuit_failure_threshold,
            circuit_cooldown_seconds=record.circuit_cooldown_seconds,
        )
        if record.config_hash != settings.configuration_fingerprint:
            raise IntegrityError("embedding resource configuration fingerprint mismatch")
        verified_secrets += 1
    ledger_details = EmbeddingLedger(context.database).verify_integrity(
        context.subject_id,
        connection=context.connection,
    )
    return {
        "embedding_resources": resource_count,
        "verified_secrets": verified_secrets,
        **ledger_details,
    }
