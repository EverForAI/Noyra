"""Offline signer preflight and operator-driven reconciliation."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from noyra.core.types import canonical_json, strict_json_loads, utc_now
from noyra.signer_policy import SignerPolicy
from noyra.signer_service import (
    SignerError,
    SignerRPC,
    SignerState,
    _hash,
    _quantity,
    _transfer_hash,
    _utc_period_keys,
    parse_transfer,
    read_bound_receipt,
)

_MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
_REVIEW = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z")


def preflight(snapshot: Path, policy: SignerPolicy) -> dict[str, bool | int]:
    """Run the production migration and policy binding in a disposable database."""
    snapshot = snapshot.resolve(strict=True)
    if not snapshot.is_file() or snapshot.stat().st_size > _MAX_SNAPSHOT_BYTES:
        raise SignerError("signer snapshot size or type is invalid")
    for suffix in ("-wal", "-shm", "-journal"):
        if snapshot.with_name(snapshot.name + suffix).exists():
            raise SignerError("signer snapshot must be standalone")
    with snapshot.open("rb") as source:
        header = source.read(100)
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise SignerError("signer snapshot must use rollback journal format")
    with (
        closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as source,
        closing(sqlite3.connect(":memory:")) as isolated,
    ):
        # Avoid implicitly treating an empty or unrelated database as signer state.
        if (
            source.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='signer_requests'"
            ).fetchone()
            is None
        ):
            raise SignerError("signer snapshot lacks request history schema")
        if source.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise SignerError("signer snapshot integrity check failed")
        source.backup(isolated)
        state = SignerState.initialize(isolated)
        state.bind_policy(policy)
        counts = isolated.execute(
            "SELECT COUNT(*) AS requests, COUNT(*) FILTER (WHERE payment_id IS NULL) AS legacy, "
            "COUNT(*) FILTER (WHERE status IN ('pending','unknown')) AS uncertain "
            "FROM signer_requests"
        ).fetchone()
        valid = state.budget_history_is_valid(isolated)
        blocked = state.signing_blocked() or state.has_unlinked_requests(isolated) or not valid
        return {
            "budget_history_consistent": valid,
            "history_blocks_transfers": blocked,
            "new_transfers_permitted_by_policy_and_history": policy.enabled and not blocked,
            "policy_enabled": policy.enabled,
            "independent_order_approval_required": policy.order_approvals is not None,
            "request_count": counts["requests"],
            "unlinked_legacy_count": counts["legacy"],
            "uncertain_count": counts["uncertain"],
        }


def _read_current_request(
    state: SignerState, policy: SignerPolicy, request_id: str, tx_hash: str
) -> sqlite3.Row:
    connection = state.connection
    state.require_current_policy(policy)
    binding = connection.execute(
        "SELECT value FROM signer_policy_metadata WHERE key='wallet_binding'"
    ).fetchone()
    if binding is None or binding[0] != state._policy_binding(policy):
        raise SignerError("signer history belongs to another wallet")
    row = connection.execute(
        "SELECT * FROM signer_requests WHERE request_id=?", (request_id,)
    ).fetchone()
    if not isinstance(row, sqlite3.Row) or row["tx_hash"] != tx_hash:
        raise SignerError("request and transaction hash do not match")
    return row


def reconcile(
    path: Path,
    policy: SignerPolicy,
    rpc: SignerRPC,
    *,
    request_id: str,
    tx_hash: str,
    review_reference: str,
    clock: Callable[[], str] = utc_now,
) -> dict[str, object]:
    """Reconcile a particular stored transaction using canonical finalized inclusion."""
    if not 1 <= len(request_id) <= 256 or _REVIEW.fullmatch(review_reference) is None:
        raise SignerError("request identity or review reference is invalid")
    tx_hash = _hash(tx_hash)
    path = path.resolve(strict=True)
    if not path.is_file():
        raise SignerError("signer state must be an existing database file")
    effective_uid = getattr(os, "geteuid", None)
    if effective_uid is not None and effective_uid() != path.stat().st_uid:
        raise SignerError("reconciliation must run as the signer database owner")
    uri = path.as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as connection:
        connection.row_factory = sqlite3.Row
        state = SignerState(connection)
        row = _read_current_request(state, policy, request_id, tx_hash)
        if row["status"] not in {"pending", "unknown", "broadcast"}:
            raise SignerError("signer request state is invalid")
        if row["status"] == "broadcast" and row["payment_id"] is not None:
            result = _prior_reconciliation(connection, request_id, tx_hash, review_reference)
            if result is not None:
                return result
            raise SignerError("request already has a recorded broadcast")
        transfer = parse_transfer(strict_json_loads(row["transfer_json"]))
        if (
            row["envelope_status"] != "bound"
            or transfer.source_address != policy.source_address
            or transfer.chain_id != policy.chain_id
            or transfer.chain_id != row["chain_id"]
            or transfer.nonce != row["nonce"]
            or transfer.gas_limit != row["gas_limit"]
            or transfer.max_fee_per_gas != row["max_fee_per_gas"]
            or _transfer_hash(transfer) != row["transfer_hash"]
        ):
            raise SignerError("stored envelope does not match the signer request")
        if not state.budget_history_is_valid(connection):
            raise SignerError("signer budget history is inconsistent")
        if _quantity(rpc.call("eth_chainId", [])) != policy.chain_id:
            raise SignerError("chain id mismatch")
        receipt = read_bound_receipt(rpc, tx_hash, transfer, require_finality=True)
        if receipt is None:
            raise SignerError("finalized receipt unavailable")

        with connection:
            connection.execute("BEGIN IMMEDIATE")
            current = _read_current_request(state, policy, request_id, tx_hash)
            if dict(current) != dict(row) or not state.budget_history_is_valid(connection):
                raise SignerError("signer state changed during reconciliation")
            if (
                connection.execute(
                    "SELECT 1 FROM signer_requests WHERE request_id<>? AND chain_id=? "
                    "AND (nonce=? OR tx_hash=?) LIMIT 1",
                    (request_id, transfer.chain_id, transfer.nonce, tx_hash),
                ).fetchone()
                is not None
            ):
                raise SignerError("signer history has conflicting transaction ownership")
            reviewed_at = clock()
            daily, monthly = _utc_period_keys(reviewed_at)
            payment_id = row["payment_id"]
            if payment_id is None:
                payment_id = "legacy:" + request_id
                exposure = int(transfer.value) + transfer.gas_limit * int(transfer.max_fee_per_gas)
                connection.execute(
                    "INSERT INTO signer_payment_authorizations "
                    "(payment_id,request_id,transfer_hash,transfer_json,authorized_at,daily_period,"
                    "monthly_period,exposure,policy_digest,status) "
                    "VALUES(?,?,?,?,?,?,?,?,'legacy_unbound_policy','broadcast')",
                    (
                        payment_id,
                        request_id,
                        row["transfer_hash"],
                        canonical_json(transfer.model_dump(mode="json")),
                        reviewed_at,
                        daily,
                        monthly,
                        str(exposure),
                    ),
                )
            else:
                updated = connection.execute(
                    "UPDATE signer_payment_authorizations SET status='broadcast' "
                    "WHERE payment_id=? AND request_id=? AND status=?",
                    (payment_id, request_id, row["status"]),
                )
                if updated.rowcount != 1:
                    raise SignerError("signer request lacks its budget authorization")
            connection.execute(
                "UPDATE signer_requests SET status='broadcast', "
                "accepted_at=COALESCE(accepted_at,?), "
                "payment_id=? WHERE request_id=?",
                (reviewed_at, payment_id, request_id),
            )
            if not state.budget_history_is_valid(connection):
                raise SignerError("reconciliation would leave inconsistent signer history")
            if row["payment_id"] is None and not state.has_unlinked_requests(connection):
                connection.execute(
                    "UPDATE signer_policy_metadata SET value='0' WHERE key=? AND value='1'",
                    (state._BLOCKED_KEY,),
                )
            result = {
                "block_hash": receipt.block_hash,
                "block_number": receipt.block_number,
                "chain_status": receipt.status,
                "history_blocked_after_review": state.signing_blocked(),
                "legacy_charged_at_review": row["payment_id"] is None,
                "reviewed_at": reviewed_at,
                "tx_hash": tx_hash,
            }
            connection.execute(
                "CREATE TABLE IF NOT EXISTS signer_reconciliation_audit ("
                "request_id TEXT PRIMARY KEY, review_reference TEXT NOT NULL, "
                "result_json TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO signer_reconciliation_audit VALUES (?,?,?)",
                (request_id, review_reference, canonical_json(result)),
            )
        return result


def _prior_reconciliation(
    connection: sqlite3.Connection, request_id: str, tx_hash: str, review_reference: str
) -> dict[str, object] | None:
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='signer_reconciliation_audit'"
        ).fetchone()
        is None
    ):
        return None
    recorded = connection.execute(
        "SELECT * FROM signer_reconciliation_audit WHERE request_id=?", (request_id,)
    ).fetchone()
    if recorded is None:
        return None
    result = strict_json_loads(recorded["result_json"])
    if (
        not isinstance(result, dict)
        or recorded["review_reference"] != review_reference
        or result.get("tx_hash") != tx_hash
    ):
        raise SignerError("request already has a different reconciliation record")
    return result
