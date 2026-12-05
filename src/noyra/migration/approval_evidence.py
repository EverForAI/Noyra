"""Typed provenance over existing immutable migration audit records."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from noyra.core.types import content_hash, strict_json_loads

from .policy import MigrationStore

if TYPE_CHECKING:
    from noyra.core.database import Database

ReviewKind = Literal["principal", "legacy_binding", "actor"]
PROXY_ASSERTION_CONSUMED_ACTION = "migration_proxy_principal_assertion_consumed"


class ProxyPrincipalAssertionError(ValueError):
    """A request-bound trusted-proxy assertion could not be consumed."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


REVIEW_ACTION = "migration_review_identity_attested"


def audit_payload(row: Any) -> dict[str, Any]:
    expected = content_hash(
        {key: row[key] for key in ("subject_id", "action", "actor", "payload_json", "occurred_at")}
    )
    if row["state_hash"] != expected:
        raise ValueError("migration approval audit integrity check failed")
    value = strict_json_loads(row["payload_json"])
    if not isinstance(value, dict):
        raise ValueError("migration approval audit payload is invalid")
    return value


def consume_proxy_principal_assertion(
    database: Database,
    subject_id: str,
    *,
    nonce_digest: str,
    principal_digest: str,
    request_digest: str,
    timestamp: str,
) -> None:
    """Durably consume a v2 proxy nonce once across requests and restarts."""
    for digest in (nonce_digest, principal_digest, request_digest):
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise ValueError("migration proxy assertion digest is invalid")
    if not isinstance(timestamp, str) or not timestamp.isascii() or not timestamp.isdigit():
        raise ValueError("migration proxy assertion timestamp is invalid")
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT * FROM migration_audit_events WHERE action=? "
            "AND json_extract(payload_json,'$.nonce_digest')=? LIMIT 2",
            (PROXY_ASSERTION_CONSUMED_ACTION, nonce_digest),
        ).fetchall()
        if len(rows) > 1:
            raise ValueError("migration proxy assertion ledger contains duplicate nonce records")
        if rows:
            row = rows[0]
            existing = audit_payload(row)
            if (
                row["actor"] != "trusted-proxy"
                or set(existing)
                != {"nonce_digest", "principal_digest", "request_digest", "timestamp"}
                or existing["nonce_digest"] != nonce_digest
                or any(
                    not isinstance(existing[key], str)
                    or len(existing[key]) != 64
                    or any(character not in "0123456789abcdef" for character in existing[key])
                    for key in ("nonce_digest", "principal_digest", "request_digest")
                )
                or not isinstance(existing["timestamp"], str)
                or not existing["timestamp"].isascii()
                or not existing["timestamp"].isdigit()
            ):
                raise ValueError("migration proxy assertion ledger is invalid")
            raise ProxyPrincipalAssertionError("migration_principal_assertion_replayed")
        MigrationStore._append_audit(
            connection,
            subject_id,
            PROXY_ASSERTION_CONSUMED_ACTION,
            "trusted-proxy",
            {
                "nonce_digest": nonce_digest,
                "principal_digest": principal_digest,
                "request_digest": request_digest,
                "timestamp": timestamp,
            },
        )


def review_kinds(connection: Any, approval: Any) -> set[str]:
    rows = connection.execute(
        "SELECT * FROM migration_audit_events WHERE subject_id=? AND action=? "
        "AND json_extract(payload_json,'$.approval_id')=?",
        (approval["subject_id"], REVIEW_ACTION, approval["approval_id"]),
    ).fetchall()
    result: set[str] = set()
    for row in rows:
        payload = audit_payload(row)
        if (
            set(payload)
            != {"approval_id", "proposal_id", "identity_binding", "policy_revision", "kind"}
            or any(
                payload[key] != approval[key]
                for key in ("approval_id", "proposal_id", "identity_binding", "policy_revision")
            )
            or payload["kind"] not in {"principal", "legacy_binding", "actor"}
        ):
            raise ValueError("migration review provenance binding mismatch")
        result.add(payload["kind"])
    return result


def record_review(connection: Any, approval: Any, kind: ReviewKind) -> None:
    if kind in review_kinds(connection, approval):
        return
    MigrationStore._append_audit(
        connection,
        approval["subject_id"],
        REVIEW_ACTION,
        approval["actor"],
        {
            key: approval[key]
            for key in ("approval_id", "proposal_id", "identity_binding", "policy_revision")
        }
        | {"kind": kind},
    )
