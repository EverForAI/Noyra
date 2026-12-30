"""Loopback-only HTTPS wallet signer service primitives.

The service deliberately keeps the private account behind a small protocol
boundary.  It is suitable for the staging self-hosted signer; it is not a
cloud KMS or an HSM.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
import secrets
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, RLock
from typing import Any, Protocol

import httpx
from eth_account.messages import encode_defunct
from eth_account.signers.local import LocalAccount
from eth_utils import to_checksum_address  # type: ignore[attr-defined]

from noyra.core.deadline import monotonic_time, operation_deadline, remaining_seconds
from noyra.core.http import (
    PublicDNSHTTPTransport,
    SyncHTTPTimeoutHook,
    call_sync_http_with_deadline,
    read_bounded_sync_response,
)
from noyra.core.request_io import DeadlineRequestReader
from noyra.core.types import canonical_json, strict_json_loads, utc_now
from noyra.signer_policy import CHAIN_ID, SignerPolicy
from noyra.wallet.dispatch import WalletRequestFence
from noyra.wallet.execution import (
    WalletBroadcastResult,
    WalletReceipt,
    WalletUnsignedTransfer,
)
from noyra.wallet.types import SQLITE_INT64_MAX, canonical_evm_address

MAX_BODY_BYTES = 16_384
MAX_RPC_RESPONSE_BYTES = 262_144
MAX_SIGNER_WORKERS = 16
SIGNER_REQUEST_SECONDS = 30.0
_REJECTED_POST_DRAIN_SECONDS = 0.025
_LOGGER = logging.getLogger(__name__)
_PAYMENT_REQUEST_ID = re.compile(r"([A-Za-z0-9_.-]{1,128}):attempt:([1-9]|[12][0-9]|3[0-2])\Z")
ALLOWED_RPC_METHODS = frozenset(
    {
        "eth_chainId",
        "eth_getTransactionCount",
        "eth_getBalance",
        "eth_gasPrice",
        "eth_estimateGas",
        "eth_sendRawTransaction",
        "eth_getTransactionReceipt",
        "eth_getTransactionByHash",
        "eth_getBlockByNumber",
        "eth_blockNumber",
    }
)


class SignerError(RuntimeError):
    """Safe error that is suitable for returning to the signer client."""

    def __init__(
        self, message: str, *, code: str = "request_rejected", tx_hash: str | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.tx_hash = tx_hash


class SignerRPC(Protocol):
    def call(self, method: str, params: list[object]) -> object: ...


class HTTPRPC:
    """Small HTTPS JSON-RPC client with an explicit method allow-list."""

    def __init__(self, url: str, chain_id: int, *, timeout: float = 15.0) -> None:
        from noyra.wallet.types import _rpc_url

        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("rpc timeout is invalid")
        self.url = _rpc_url(url)
        self.chain_id = chain_id
        self.timeout = timeout
        self.client = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=PublicDNSHTTPTransport(
                max_connections=4, remaining=lambda: remaining_seconds(timeout)
            ),
        )

    def call(self, method: str, params: list[object]) -> object:
        if method not in ALLOWED_RPC_METHODS:
            raise SignerError("rpc operation is not allowed")
        hook = SyncHTTPTimeoutHook()
        try:
            budget = remaining_seconds(self.timeout)
            end = monotonic_time() + budget

            def request() -> bytes:
                # Authorization is enforced by the engine; this trace fence
                # prevents a timed-out worker from starting a late RPC send.
                fence = WalletRequestFence(end, hook, payment=False)
                try:
                    with operation_deadline(budget):
                        fence.check_deadline()
                        with self.client.stream(
                            "POST",
                            self.url,
                            json={
                                "jsonrpc": "2.0",
                                "id": "noyra-signer-v1",
                                "method": method,
                                "params": params,
                            },
                            headers={
                                "Accept": "application/json",
                                "Accept-Encoding": "identity",
                                "Content-Type": "application/json",
                            },
                            timeout=httpx.Timeout(remaining_seconds(budget)),
                            extensions={"trace": fence.trace},
                        ) as response:
                            hook.register(response)
                            try:
                                if response.status_code != 200:
                                    raise SignerError("rpc unavailable")
                                if (
                                    response.headers.get("Content-Encoding", "identity").lower()
                                    != "identity"
                                ):
                                    raise SignerError("rpc response encoding is invalid")
                                return read_bounded_sync_response(
                                    response,
                                    max_body_bytes=MAX_RPC_RESPONSE_BYTES,
                                    total_timeout_seconds=budget,
                                    deadline=end,
                                )
                            finally:
                                hook.clear(response)
                finally:
                    fence.close()

            body = strict_json_loads(
                call_sync_http_with_deadline(request, timeout=budget, on_timeout=hook.cancel)
            )
            if (
                not isinstance(body, dict)
                or body.get("jsonrpc") != "2.0"
                or body.get("id") != "noyra-signer-v1"
            ):
                raise SignerError("rpc response is invalid")
            if "error" in body or "result" not in body:
                raise SignerError("rpc request rejected")
            return body["result"]
        except SignerError:
            raise
        except Exception as exc:
            # The engine persists unknown for every sendRawTransaction failure.
            # This client never retries, including on deadline failure.
            raise SignerError("rpc unavailable") from exc

    def close(self) -> None:
        self.client.close()


def _quantity(value: object, *, maximum: int = 2**256 - 1) -> int:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise SignerError("rpc response is invalid")
    try:
        result = int(value, 16)
    except ValueError as exc:
        raise SignerError("rpc response is invalid") from exc
    if result < 0 or result > maximum:
        raise SignerError("rpc response is invalid")
    return result


def _hash(value: object) -> str:
    if not isinstance(value, str) or len(value) != 66 or not value.startswith("0x"):
        raise SignerError("receipt is invalid")
    try:
        int(value[2:], 16)
    except ValueError as exc:
        raise SignerError("receipt is invalid") from exc
    return value.lower()


def parse_transfer(payload: object) -> WalletUnsignedTransfer:
    """Parse the exact fixed transfer envelope used by Noyra."""
    if not isinstance(payload, Mapping):
        raise SignerError("invalid transfer")
    expected = {
        "chain_id",
        "nonce",
        "gas_limit",
        "max_fee_per_gas",
        "source_address",
        "to_address",
        "value",
        "data",
        "asset_type",
        "contract_address",
    }
    if set(payload) != expected:
        raise SignerError("invalid transfer")
    try:
        transfer = WalletUnsignedTransfer.model_validate(dict(payload), strict=True)
    except Exception as exc:
        raise SignerError("invalid transfer") from exc
    if transfer.chain_id != CHAIN_ID or transfer.asset_type != "native":
        raise SignerError("invalid transfer")
    return transfer


def _transfer_hash(transfer: WalletUnsignedTransfer) -> str:
    encoded = canonical_json(transfer.model_dump(mode="json"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _utc_period_keys(value: str) -> tuple[str, str]:
    from datetime import UTC, datetime

    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("authorization timestamp has no timezone")
    normalized = parsed.astimezone(UTC)
    day = normalized.date().isoformat()
    return day, day[:7]


class SignerState:
    """Durable request and conservative signer-budget state."""

    _MIGRATION_KEY = "signer_policy_budget_v1_migrated"
    _BLOCKED_KEY = "signer_policy_budget_blocked"
    _APPROVAL_AUDIENCE = "order_approval_audience"
    _APPROVAL_VERSION = "order_approval_initial_policy_version"

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.lock = RLock()

    @classmethod
    def open(cls, path: str | Any) -> SignerState:
        connection = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("PRAGMA journal_mode=WAL")
            return cls.initialize(connection)
        except BaseException:
            with suppress(sqlite3.Error):
                connection.rollback()
            connection.close()
            raise

    @classmethod
    def initialize(cls, connection: sqlite3.Connection) -> SignerState:
        """Initialize an owned connection, including an isolated preflight copy."""
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS signer_requests ("
            "request_id TEXT PRIMARY KEY, transfer_hash TEXT NOT NULL, status TEXT NOT NULL,"
            "tx_hash TEXT, chain_id INTEGER NOT NULL, nonce INTEGER NOT NULL,"
            "gas_limit INTEGER NOT NULL, max_fee_per_gas TEXT NOT NULL, accepted_at TEXT,"
            "transfer_json TEXT, envelope_status TEXT NOT NULL DEFAULT 'legacy_unbound',"
            "payment_id TEXT)"
        )
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(signer_requests)")}
        if "transfer_json" not in columns:
            connection.execute("ALTER TABLE signer_requests ADD COLUMN transfer_json TEXT")
        if "envelope_status" not in columns:
            connection.execute(
                "ALTER TABLE signer_requests ADD COLUMN envelope_status TEXT "
                "NOT NULL DEFAULT 'legacy_unbound'"
            )
        if "payment_id" not in columns:
            connection.execute("ALTER TABLE signer_requests ADD COLUMN payment_id TEXT")
        candidates = connection.execute(
            "SELECT * FROM signer_requests WHERE envelope_status IS NULL "
            "OR envelope_status!='bound'"
        )
        while rows := candidates.fetchmany(256):
            for row in rows:
                bound = False
                try:
                    transfer = parse_transfer(strict_json_loads(row["transfer_json"]))
                    bound = (
                        _transfer_hash(transfer) == row["transfer_hash"]
                        and transfer.chain_id == row["chain_id"]
                        and transfer.nonce == row["nonce"]
                        and transfer.gas_limit == row["gas_limit"]
                        and transfer.max_fee_per_gas == row["max_fee_per_gas"]
                    )
                except (SignerError, TypeError, ValueError):
                    pass
                connection.execute(
                    "UPDATE signer_requests SET envelope_status=? WHERE request_id=?",
                    ("bound" if bound else "legacy_unbound", row["request_id"]),
                )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS signer_payment_authorizations ("
            "payment_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,"
            "transfer_hash TEXT NOT NULL, transfer_json TEXT NOT NULL,"
            "authorized_at TEXT NOT NULL, daily_period TEXT NOT NULL,"
            "monthly_period TEXT NOT NULL, exposure TEXT NOT NULL,"
            "policy_digest TEXT NOT NULL, policy_version INTEGER, status TEXT NOT NULL "
            "CHECK(status IN ('pending','unknown','broadcast')))"
        )
        auth_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(signer_payment_authorizations)")
        }
        if "order_approval_digest" not in auth_columns:
            connection.execute(
                "ALTER TABLE signer_payment_authorizations ADD COLUMN order_approval_digest TEXT"
            )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS signer_policy_metadata ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        migrated = connection.execute(
            "SELECT value FROM signer_policy_metadata WHERE key=?", (cls._MIGRATION_KEY,)
        ).fetchone()
        if migrated is None:
            blocked = False
            legacy_requests = connection.execute(
                "SELECT * FROM signer_requests WHERE payment_id IS NULL ORDER BY request_id"
            )
            for row in legacy_requests:
                try:
                    if (
                        row["status"] != "broadcast"
                        or row["accepted_at"] is None
                        or row["envelope_status"] != "bound"
                    ):
                        raise ValueError("legacy request is not safely settled")
                    _hash(row["tx_hash"])
                    transfer = parse_transfer(strict_json_loads(row["transfer_json"]))
                    if (
                        _transfer_hash(transfer) != row["transfer_hash"]
                        or transfer.chain_id != row["chain_id"]
                        or transfer.nonce != row["nonce"]
                        or transfer.gas_limit != row["gas_limit"]
                        or transfer.max_fee_per_gas != row["max_fee_per_gas"]
                    ):
                        raise ValueError("legacy request envelope does not match")
                    daily_period, monthly_period = _utc_period_keys(row["accepted_at"])
                    payment_id = "legacy:" + str(row["request_id"])
                    exposure = int(transfer.value) + transfer.gas_limit * int(
                        transfer.max_fee_per_gas
                    )
                    connection.execute(
                        "INSERT INTO signer_payment_authorizations("
                        "payment_id,request_id,transfer_hash,transfer_json,authorized_at,"
                        "daily_period,monthly_period,exposure,policy_digest,status) "
                        "VALUES(?,?,?,?,?,?,?,?,?,'broadcast')",
                        (
                            payment_id,
                            row["request_id"],
                            row["transfer_hash"],
                            canonical_json(transfer.model_dump(mode="json")),
                            row["accepted_at"],
                            daily_period,
                            monthly_period,
                            str(exposure),
                            "legacy_unbound_policy",
                        ),
                    )
                    connection.execute(
                        "UPDATE signer_requests SET payment_id=? WHERE request_id=?",
                        (payment_id, row["request_id"]),
                    )
                except (SignerError, TypeError, ValueError, OverflowError):
                    blocked = True
            connection.execute(
                "INSERT INTO signer_policy_metadata(key,value) VALUES(?,?)",
                (cls._MIGRATION_KEY, "1"),
            )
            connection.execute(
                "INSERT INTO signer_policy_metadata(key,value) VALUES(?,?)",
                (cls._BLOCKED_KEY, "1" if blocked else "0"),
            )
        if migrated is not None and migrated["value"] != "1":
            raise ValueError("signer budget schema version is invalid")
        if migrated is not None and cls.has_unlinked_requests(connection):
            cls.mark_reconciliation_required(connection)
        if not cls.budget_history_is_valid(connection):
            cls.mark_reconciliation_required(connection)
        for column in ("daily_period", "monthly_period", "status"):
            connection.execute(
                f"CREATE INDEX IF NOT EXISTS signer_authorization_{column} "
                f"ON signer_payment_authorizations({column})"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS signer_requests_payment ON signer_requests(payment_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS signer_requests_nonce ON signer_requests(chain_id, nonce)"
        )
        connection.execute(
            "CREATE TRIGGER IF NOT EXISTS signer_requires_policy_authorization "
            "BEFORE INSERT ON signer_requests WHEN NEW.payment_id IS NULL "
            "BEGIN SELECT RAISE(ABORT, 'signer policy authorization required'); END"
        )
        # A previous binary still writes to this table before broadcast. The
        # storage guard also rejects its inserts after independent approval is bound.
        connection.execute(
            "CREATE TRIGGER IF NOT EXISTS signer_requires_independent_order_approval "
            "BEFORE INSERT ON signer_requests "
            "WHEN EXISTS (SELECT 1 FROM signer_policy_metadata "
            "WHERE key='order_approval_audience') "
            "AND NOT EXISTS (SELECT 1 FROM signer_payment_authorizations AS auth "
            "WHERE auth.payment_id=NEW.payment_id AND auth.request_id=NEW.request_id "
            "AND auth.transfer_hash=NEW.transfer_hash AND auth.status='pending' "
            "AND length(auth.order_approval_digest)=64 "
            "AND auth.policy_digest=(SELECT value FROM signer_policy_metadata "
            "WHERE key='policy_digest')) "
            "BEGIN SELECT RAISE(ABORT,'independent order approval required'); END"
        )
        connection.commit()
        return cls(connection)

    @classmethod
    def budget_history_is_valid(cls, connection: sqlite3.Connection) -> bool:
        # Existing rows stay readable for reconciliation even when a mismatch
        # disables new authorization. Never rebuild exposure from guesses.
        approval_binding = cls._approval_binding(connection)
        required_since = approval_binding[1] if approval_binding is not None else None
        rows = connection.execute(
            "SELECT auth.*, requests.status AS request_status, "
            "requests.payment_id AS request_payment_id, requests.transfer_hash AS request_hash, "
            "requests.transfer_json AS request_envelope, requests.chain_id, requests.nonce, "
            "requests.gas_limit, requests.max_fee_per_gas "
            "FROM signer_payment_authorizations AS auth "
            "LEFT JOIN signer_requests AS requests ON requests.request_id=auth.request_id"
        )
        for row in rows:
            try:
                transfer = parse_transfer(strict_json_loads(row["transfer_json"]))
                expected_exposure = int(transfer.value) + transfer.gas_limit * int(
                    transfer.max_fee_per_gas
                )
                if (
                    (
                        (
                            row["policy_digest"] == "legacy_unbound_policy"
                            and row["policy_version"] is None
                        )
                        or (
                            isinstance(row["policy_digest"], str)
                            and re.fullmatch(r"[0-9a-f]{64}", row["policy_digest"]) is not None
                            and type(row["policy_version"]) is int
                            and row["policy_version"] > 0
                        )
                    )
                    and (
                        required_since is None
                        or row["policy_version"] is None
                        or row["policy_version"] < required_since
                        or (
                            isinstance(row["order_approval_digest"], str)
                            and re.fullmatch(r"[0-9a-f]{64}", row["order_approval_digest"])
                            is not None
                        )
                    )
                    and row["request_status"] == row["status"]
                    and row["request_payment_id"] == row["payment_id"]
                    and row["request_hash"] == row["transfer_hash"] == _transfer_hash(transfer)
                    and row["request_envelope"] is not None
                    and _transfer_hash(parse_transfer(strict_json_loads(row["request_envelope"])))
                    == row["transfer_hash"]
                    and (row["daily_period"], row["monthly_period"])
                    == _utc_period_keys(row["authorized_at"])
                    and row["exposure"] == str(expected_exposure)
                    and row["chain_id"] == transfer.chain_id
                    and row["nonce"] == transfer.nonce
                    and row["gas_limit"] == transfer.gas_limit
                    and row["max_fee_per_gas"] == transfer.max_fee_per_gas
                ):
                    continue
            except (SignerError, TypeError, ValueError, OverflowError):
                pass
            return False
        return True

    @classmethod
    def mark_reconciliation_required(cls, connection: sqlite3.Connection) -> None:
        connection.execute(
            "UPDATE signer_policy_metadata SET value='1' WHERE key=?", (cls._BLOCKED_KEY,)
        )

    @staticmethod
    def has_unlinked_requests(connection: sqlite3.Connection) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM signer_requests AS requests "
                "LEFT JOIN signer_payment_authorizations AS auth "
                "ON auth.request_id=requests.request_id "
                "WHERE requests.payment_id IS NULL OR auth.request_id IS NULL "
                "OR requests.payment_id!=auth.payment_id LIMIT 1"
            ).fetchone()
            is not None
        )

    @staticmethod
    def _policy_binding(policy: SignerPolicy) -> str:
        return canonical_json([policy.signer_id, policy.chain_id, policy.source_address])

    @classmethod
    def _approval_binding(cls, connection: sqlite3.Connection) -> tuple[str, int] | None:
        values = dict(
            connection.execute(
                "SELECT key,value FROM signer_policy_metadata WHERE key IN (?,?)",
                (cls._APPROVAL_AUDIENCE, cls._APPROVAL_VERSION),
            )
        )
        if not values:
            return None
        audience = values.get(cls._APPROVAL_AUDIENCE)
        version = values.get(cls._APPROVAL_VERSION)
        if (
            not isinstance(audience, str)
            or re.fullmatch(r"[0-9a-f]{32}", audience) is None
            or version is None
        ):
            raise ValueError("signer order approval binding is invalid")
        initial_version = int(version)
        if initial_version < 1:
            raise ValueError("signer order approval binding is invalid")
        return audience, initial_version

    def bind_policy(self, policy: SignerPolicy) -> None:
        with self.lock, self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            saved = dict(
                self.connection.execute(
                    "SELECT key, value FROM signer_policy_metadata WHERE key IN "
                    "('wallet_binding','policy_version','policy_digest')"
                )
            )
            binding = self._policy_binding(policy)
            approval_binding = self._approval_binding(self.connection)
            approvals = policy.order_approvals
            if approval_binding is not None and (
                approvals is None or approvals.audience != approval_binding[0]
            ):
                raise ValueError("signer order approval cannot be disabled or rebound")
            if saved:
                if saved.get("wallet_binding") != binding or set(saved) != {
                    "wallet_binding",
                    "policy_version",
                    "policy_digest",
                }:
                    raise ValueError("signer budget belongs to a different wallet")
                previous_version = int(saved["policy_version"])
                if policy.policy_version < previous_version or (
                    policy.policy_version == previous_version
                    and policy.digest != saved["policy_digest"]
                ):
                    raise ValueError("signer policy update requires a higher version")
                if policy.policy_version == previous_version:
                    return
            self.connection.executemany(
                "INSERT INTO signer_policy_metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    ("wallet_binding", binding),
                    ("policy_version", str(policy.policy_version)),
                    ("policy_digest", policy.digest),
                ),
            )

            if approvals is not None and approval_binding is None:
                self.connection.executemany(
                    "INSERT INTO signer_policy_metadata(key,value) VALUES(?,?)",
                    (
                        (self._APPROVAL_AUDIENCE, approvals.audience),
                        (self._APPROVAL_VERSION, str(policy.policy_version)),
                    ),
                )

    def require_current_policy(self, policy: SignerPolicy) -> None:
        row = self.connection.execute(
            "SELECT value FROM signer_policy_metadata WHERE key='policy_digest'"
        ).fetchone()
        if row is None or row["value"] != policy.digest:
            raise SignerError("signer policy has changed", code="policy_denied")

    def signing_blocked(self) -> bool:
        row = self.connection.execute(
            "SELECT value FROM signer_policy_metadata WHERE key=?", (self._BLOCKED_KEY,)
        ).fetchone()
        return row is None or row["value"] != "0"

    def close(self) -> None:
        self.connection.close()


class SignerEngine:
    def __init__(
        self,
        *,
        account: LocalAccount,
        signer_id: str,
        chain_id: int = CHAIN_ID,
        rpc: SignerRPC,
        state: SignerState,
        policy: SignerPolicy,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        if not isinstance(account, LocalAccount):
            raise ValueError("signer account is invalid")
        if not isinstance(signer_id, str) or not signer_id.strip():
            raise ValueError("signer identity is invalid")
        if chain_id != CHAIN_ID:
            raise ValueError("signer chain is invalid")
        self.account = account
        self.address = canonical_evm_address(account.address)
        self.signer_id = signer_id.strip()
        self.chain_id = chain_id
        if (
            policy.signer_id != signer_id
            or policy.chain_id != chain_id
            or policy.source_address != canonical_evm_address(account.address)
        ):
            raise ValueError("signer policy identity is invalid")
        self.rpc = rpc
        state.bind_policy(policy)
        self.state = state
        self.policy = policy
        self.clock = clock

    def _check_chain(self) -> None:
        if _quantity(self.rpc.call("eth_chainId", []), maximum=SQLITE_INT64_MAX) != self.chain_id:
            raise SignerError("chain id mismatch")

    def _admit(self, transfer: WalletUnsignedTransfer) -> None:
        self._check_chain()
        nonce = _quantity(
            self.rpc.call("eth_getTransactionCount", [self.address, "pending"]),
            maximum=SQLITE_INT64_MAX,
        )
        if nonce != transfer.nonce:
            raise SignerError("nonce conflict", code="nonce_conflict")
        gas = _quantity(
            self.rpc.call("eth_estimateGas", [self._rpc_transfer(transfer)]), maximum=30_000_000
        )
        fee = _quantity(self.rpc.call("eth_gasPrice", []))
        if gas > transfer.gas_limit or fee <= 0 or fee > int(transfer.max_fee_per_gas):
            raise SignerError("gas or fee exceeds envelope")
        balance = _quantity(self.rpc.call("eth_getBalance", [self.address, "pending"]))
        if balance < int(transfer.value) + transfer.gas_limit * int(transfer.max_fee_per_gas):
            raise SignerError("insufficient balance")

    @staticmethod
    def _rpc_transfer(transfer: WalletUnsignedTransfer) -> dict[str, object]:
        return {
            "from": transfer.source_address,
            "to": transfer.to_address,
            "value": hex(int(transfer.value)),
            "data": transfer.data,
        }

    def _sign(self, transfer: WalletUnsignedTransfer) -> tuple[str, str]:
        try:
            transaction: Any = {
                "chainId": transfer.chain_id,
                "nonce": transfer.nonce,
                "gas": transfer.gas_limit,
                "gasPrice": int(transfer.max_fee_per_gas),
                "to": to_checksum_address(transfer.to_address),
                "value": int(transfer.value),
                "data": transfer.data,
            }
            signed = self.account.sign_transaction(transaction)
            raw = "0x" + bytes(signed.raw_transaction).hex()
            tx_hash = "0x" + bytes(signed.hash).hex()
            return raw, tx_hash
        except Exception as exc:
            raise SignerError("signing failed") from exc

    def prove_identity(self, signer_id: str, challenge: str) -> str:
        if (
            signer_id != self.signer_id
            or not isinstance(challenge, str)
            or not 1 <= len(challenge) <= 4096
        ):
            raise SignerError("identity rejected")
        try:
            context = strict_json_loads(challenge)
            fields = {
                "domain",
                "task_id",
                "target_id",
                "manifest_digest",
                "target_identity",
                "signer_id",
                "nonce",
            }
            if not isinstance(context, dict) or set(context) != fields:
                raise ValueError("identity context is invalid")
            if (
                context["domain"] != "noyra-migration-wallet/v1"
                or context["signer_id"] != self.signer_id
            ):
                raise ValueError("identity domain is invalid")
            for key in ("task_id", "target_id", "target_identity"):
                value = context[key]
                if (
                    not isinstance(value, str)
                    or not value
                    or len(value) > 512
                    or any(ord(c) < 32 for c in value)
                ):
                    raise ValueError("identity binding is invalid")
            for key in ("manifest_digest", "nonce"):
                value = context[key]
                if (
                    not isinstance(value, str)
                    or len(value) != 64
                    or any(c not in "0123456789abcdef" for c in value)
                ):
                    raise ValueError("identity digest is invalid")
            canonical = canonical_json(context)
            if challenge != canonical:
                raise ValueError("identity encoding is invalid")
            return "0x" + self.account.sign_message(encode_defunct(text=canonical)).signature.hex()
        except Exception as exc:
            raise SignerError("identity rejected") from exc

    def nonce(self, address: str, chain_id: int) -> int:
        if canonical_evm_address(address) != self.address or chain_id != self.chain_id:
            raise SignerError("nonce request rejected")
        self._check_chain()
        return _quantity(
            self.rpc.call("eth_getTransactionCount", [self.address, "pending"]),
            maximum=SQLITE_INT64_MAX,
        )

    def fee_quote(self, transfer: WalletUnsignedTransfer) -> tuple[int, str]:
        checked = parse_transfer(transfer.model_dump(mode="json"))
        if checked.source_address != self.address:
            raise SignerError("transfer source rejected")
        self._check_chain()
        gas = _quantity(
            self.rpc.call("eth_estimateGas", [self._rpc_transfer(checked)]), maximum=30_000_000
        )
        fee = _quantity(self.rpc.call("eth_gasPrice", []))
        gas = max(21_000, (gas * 120 + 99) // 100)
        if gas > 30_000_000 or fee <= 0:
            raise SignerError("fee quote unavailable")
        return gas, str(fee * 2)

    def transfer(
        self,
        request_id: str,
        payment_id: str | None,
        transfer: WalletUnsignedTransfer,
    ) -> WalletBroadcastResult:
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 256:
            raise SignerError("request identity is invalid")
        if payment_id is not None:
            match = _PAYMENT_REQUEST_ID.fullmatch(request_id)
            if not isinstance(payment_id, str) or match is None or match[1] != payment_id:
                raise SignerError("payment identity is invalid")
        checked = parse_transfer(transfer.model_dump(mode="json"))
        if checked.source_address != self.address:
            raise SignerError("transfer source rejected")
        transfer_hash = _transfer_hash(checked)
        connection = self.state.connection
        with self.state.lock:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT * FROM signer_requests WHERE request_id=?", (request_id,)
                ).fetchone()
                if existing is not None:
                    if payment_id is not None and existing["payment_id"] not in (
                        None,
                        payment_id,
                        "legacy:" + request_id,
                    ):
                        raise SignerError(
                            "request identity is already bound", code="request_conflict"
                        )
                    return self._replay(existing, transfer_hash)
                if payment_id is None:
                    raise SignerError("signer protocol upgrade required", code="upgrade_required")
                prior = connection.execute(
                    "SELECT * FROM signer_requests WHERE payment_id=? "
                    "OR (request_id > ? AND request_id < ? "
                    "AND (payment_id IS NULL OR payment_id='legacy:' || request_id)) "
                    "ORDER BY CASE status WHEN 'broadcast' THEN 1 ELSE 0 END LIMIT 1",
                    (payment_id, payment_id + ":attempt:", payment_id + ":attempt;"),
                ).fetchone()
                if prior is not None:
                    return self._replay(prior, transfer_hash)
                if self.state.signing_blocked():
                    raise SignerError(
                        "legacy signer state requires reconciliation",
                        code="legacy_reconciliation_required",
                    )
                self.state.require_current_policy(self.policy)
                try:
                    exposure = self.policy.exposure(checked)
                except ValueError as error:
                    raise SignerError(
                        "transfer denied by signer policy", code="policy_denied"
                    ) from error
                approvals = self.policy.order_approvals
                if approvals is not None:
                    self._require_order_approval(payment_id, checked, self.clock())
                prior_nonce = connection.execute(
                    "SELECT 1 FROM signer_requests WHERE chain_id=? AND nonce=? LIMIT 1",
                    (checked.chain_id, checked.nonce),
                ).fetchone()
                if prior_nonce is not None:
                    raise SignerError("signer nonce already reserved", code="nonce_conflict")
                self._admit(checked)
                authorized_at = self.clock()
                daily, monthly = _utc_period_keys(authorized_at)
                self._check_budget(daily, monthly, exposure)
                approval_digest = (
                    self._require_order_approval(payment_id, checked, self.clock())
                    if approvals is not None
                    else None
                )
                raw, tx_hash = self._sign(checked)
                envelope = canonical_json(checked.model_dump(mode="json"))
                connection.execute(
                    "INSERT INTO signer_payment_authorizations("
                    "payment_id,request_id,transfer_hash,transfer_json,authorized_at,"
                    "daily_period,monthly_period,exposure,policy_digest,policy_version,"
                    "order_approval_digest,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending')",
                    (
                        payment_id,
                        request_id,
                        transfer_hash,
                        envelope,
                        authorized_at,
                        daily,
                        monthly,
                        str(exposure),
                        self.policy.digest,
                        self.policy.policy_version,
                        approval_digest,
                    ),
                )
                connection.execute(
                    "INSERT INTO signer_requests("
                    "request_id,transfer_hash,status,tx_hash,chain_id,nonce,gas_limit,"
                    "max_fee_per_gas,transfer_json,envelope_status,payment_id) "
                    "VALUES (?,?,'pending',?,?,?,?,?,?,'bound',?)",
                    (
                        request_id,
                        transfer_hash,
                        tx_hash,
                        checked.chain_id,
                        checked.nonce,
                        checked.gas_limit,
                        checked.max_fee_per_gas,
                        envelope,
                        payment_id,
                    ),
                )
            # Committed before dispatch. Another connection only observes pending;
            # only the invocation which created it may send the signed bytes.
            try:
                returned = self.rpc.call("eth_sendRawTransaction", [raw])
                if not isinstance(returned, str) or returned.lower() != tx_hash.lower():
                    raise SignerError("broadcast response is invalid")
            except Exception as error:
                with connection:
                    self._record_outcome(payment_id, request_id, "unknown", None)
                raise SignerError(
                    "broadcast unknown", code="broadcast_unknown", tx_hash=tx_hash
                ) from error
            accepted_at = self.clock()
            with connection:
                self._record_outcome(payment_id, request_id, "broadcast", accepted_at)
            return WalletBroadcastResult(tx_hash, checked.chain_id, checked.nonce, accepted_at)

    def _require_order_approval(
        self, payment_id: str, transfer: WalletUnsignedTransfer, now: str
    ) -> str | None:
        approvals = self.policy.order_approvals
        if approvals is None:
            return None
        try:
            return approvals.require(payment_id, transfer, now)
        except (ValueError, OverflowError) as error:
            raise SignerError(
                "independent order approval denied", code="order_approval_denied"
            ) from error

    @staticmethod
    def _replay(existing: sqlite3.Row, transfer_hash: str) -> WalletBroadcastResult:
        if existing["status"] in {"pending", "unknown"}:
            tx = (
                _hash(existing["tx_hash"])
                if existing["transfer_hash"] == transfer_hash and existing["tx_hash"] is not None
                else None
            )
            raise SignerError("broadcast unknown", code="broadcast_unknown", tx_hash=tx)
        if existing["transfer_hash"] != transfer_hash:
            raise SignerError("request identity is already bound", code="request_conflict")
        if existing["status"] != "broadcast" or existing["accepted_at"] is None:
            raise SignerError("broadcast unknown", code="broadcast_unknown")
        return WalletBroadcastResult(
            _hash(existing["tx_hash"]),
            existing["chain_id"],
            existing["nonce"],
            existing["accepted_at"],
        )

    def _check_budget(self, daily: str, monthly: str, exposure: int) -> None:
        for period, count_limit, exposure_limit, query in (
            (
                daily,
                self.policy.max_daily_order_count,
                self.policy.max_daily_exposure,
                "SELECT exposure FROM signer_payment_authorizations "
                "WHERE daily_period>=? OR status IN ('pending','unknown')",
            ),
            (
                monthly,
                self.policy.max_monthly_order_count,
                self.policy.max_monthly_exposure,
                "SELECT exposure FROM signer_payment_authorizations "
                "WHERE monthly_period>=? OR status IN ('pending','unknown')",
            ),
        ):
            rows = self.state.connection.execute(query, (period,))
            used = exposure
            for count, row in enumerate(rows, start=1):
                used += int(row["exposure"])
                if count >= count_limit or used > int(exposure_limit):
                    break
            else:
                if used <= int(exposure_limit):
                    continue
            raise SignerError(
                "signer authorization budget is exhausted", code="policy_budget_exhausted"
            )

    def _record_outcome(
        self, payment_id: str, request_id: str, status: str, accepted_at: str | None
    ) -> None:
        connection = self.state.connection
        updated = connection.execute(
            "UPDATE signer_requests SET status=?, accepted_at=? "
            "WHERE request_id=? AND status='pending'",
            (status, accepted_at, request_id),
        )
        # An operator may have reconciled finalized inclusion during the send.
        if not updated.rowcount:
            return
        connection.execute(
            "UPDATE signer_payment_authorizations SET status=? WHERE payment_id=?",
            (status, payment_id),
        )

    def receipt(self, tx_hash: str, chain_id: int) -> WalletReceipt | None:
        if chain_id != self.chain_id:
            raise SignerError("receipt request rejected")
        requested = _hash(tx_hash)
        with self.state.lock:
            request = self.state.connection.execute(
                "SELECT transfer_hash,chain_id,nonce,status,transfer_json,envelope_status "
                "FROM signer_requests WHERE tx_hash=? AND chain_id=?",
                (requested, chain_id),
            ).fetchone()
        if request is None:
            return None
        if request["status"] not in {"pending", "unknown", "broadcast"}:
            raise SignerError("receipt request rejected")
        if request["envelope_status"] == "legacy_unbound":
            raise SignerError("receipt request is legacy_unbound", code="legacy_unbound")
        try:
            saved_payload = json.loads(request["transfer_json"])
            expected_transfer = parse_transfer(saved_payload)
        except (SignerError, TypeError, ValueError, KeyError) as error:
            raise SignerError("receipt request envelope is unavailable") from error
        if (
            _transfer_hash(expected_transfer) != request["transfer_hash"]
            or expected_transfer.chain_id != int(request["chain_id"])
            or expected_transfer.nonce != int(request["nonce"])
        ):
            raise SignerError("receipt request envelope is invalid")
        if expected_transfer.source_address != self.address:
            raise SignerError("receipt is invalid")
        return read_bound_receipt(self.rpc, requested, expected_transfer)


def read_bound_receipt(
    rpc: SignerRPC,
    requested: str,
    expected_transfer: WalletUnsignedTransfer,
    *,
    require_finality: bool = False,
) -> WalletReceipt | None:
    raw = rpc.call("eth_getTransactionReceipt", [requested])
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise SignerError("receipt is invalid")
    if _hash(raw.get("transactionHash")) != requested:
        raise SignerError("receipt is invalid")
    status = _quantity(raw.get("status"), maximum=1)
    block = _quantity(raw.get("blockNumber"), maximum=SQLITE_INT64_MAX)
    block_hash = _hash(raw.get("blockHash"))
    tx = rpc.call("eth_getTransactionByHash", [requested])
    if not isinstance(tx, Mapping) or _hash(tx.get("hash")) != requested:
        raise SignerError("receipt is invalid")
    if canonical_evm_address(tx.get("from", "")) != expected_transfer.source_address:
        raise SignerError("receipt is invalid")
    if _quantity(tx.get("chainId"), maximum=SQLITE_INT64_MAX) != expected_transfer.chain_id:
        raise SignerError("receipt is invalid")
    if (
        canonical_evm_address(tx.get("to", "")) != expected_transfer.to_address
        or _quantity(tx.get("nonce"), maximum=SQLITE_INT64_MAX) != expected_transfer.nonce
        or _quantity(tx.get("value")) != int(expected_transfer.value)
        or tx.get("input", tx.get("data")) != expected_transfer.data
    ):
        raise SignerError("receipt transaction does not match the broadcast request")
    canonical_block = rpc.call("eth_getBlockByNumber", [hex(block), False])
    if (
        not isinstance(canonical_block, Mapping)
        or _hash(canonical_block.get("hash")) != block_hash
        or _quantity(canonical_block.get("number"), maximum=SQLITE_INT64_MAX) != block
    ):
        raise SignerError("receipt is not canonical")
    if require_finality:
        if (
            _hash(tx.get("blockHash")) != block_hash
            or _quantity(tx.get("blockNumber"), maximum=SQLITE_INT64_MAX) != block
            or _quantity(tx.get("gas")) != expected_transfer.gas_limit
            or _quantity(tx.get("gasPrice")) != int(expected_transfer.max_fee_per_gas)
        ):
            raise SignerError("receipt transaction does not match the broadcast request")
        finalized = rpc.call("eth_getBlockByNumber", ["finalized", False])
        if not isinstance(finalized, Mapping):
            raise SignerError("finalized block unavailable")
        latest = _quantity(finalized.get("number"), maximum=SQLITE_INT64_MAX)
        finalized_hash = _hash(finalized.get("hash"))
        if latest < block or (latest == block and finalized_hash != block_hash):
            raise SignerError("receipt is not finalized")
        # Recheck the inclusion block after reading the provider's finalized head.
        rechecked = rpc.call("eth_getBlockByNumber", [hex(block), False])
        if (
            not isinstance(rechecked, Mapping)
            or _hash(rechecked.get("hash")) != block_hash
            or _quantity(rechecked.get("number"), maximum=SQLITE_INT64_MAX) != block
        ):
            raise SignerError("receipt is not canonical")
    else:
        latest = _quantity(rpc.call("eth_blockNumber", []), maximum=SQLITE_INT64_MAX)
    return WalletReceipt(
        requested,
        expected_transfer.chain_id,
        1 if status == 1 else 0,
        block,
        block_hash.lower(),
        max(0, latest - block + 1),
    )


class SignerHTTPServer(ThreadingHTTPServer):
    def __init__(
        self, engine: SignerEngine, *, bearer_token: str, host: str = "127.0.0.1", port: int = 8780
    ):
        if host != "127.0.0.1":
            raise ValueError("signer host must be loopback")
        if (
            not isinstance(bearer_token, str)
            or not bearer_token
            or len(bearer_token) > 4096
            or not bearer_token.isascii()
        ):
            raise ValueError("signer token is invalid")
        self.engine = engine
        self.bearer_token = bearer_token
        self._worker_slots = BoundedSemaphore(MAX_SIGNER_WORKERS)
        super().__init__((host, port), self._handler())
        self.url = f"http://{host}:{self.server_port}"

    daemon_threads = True

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._worker_slots.acquire(blocking=False):
            with suppress(OSError):
                request.settimeout(0.1)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                    b"Content-Length: 0\r\n\r\n"
                )
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._worker_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "NoyraSigner/1"

            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(SIGNER_REQUEST_SECONDS)
                self._request_reader = DeadlineRequestReader(
                    self.rfile,
                    self.connection,
                    SIGNER_REQUEST_SECONDS,
                    max_bytes=MAX_BODY_BYTES + 16_384,
                )
                self.rfile = io.BufferedReader(self._request_reader)

            def handle_one_request(self) -> None:
                try:
                    with operation_deadline(SIGNER_REQUEST_SECONDS):
                        super().handle_one_request()
                except OSError:
                    self.close_connection = True

            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_POST(self) -> None:
                authorization = self.headers.get("Authorization", "")
                if not authorization.isascii() or not secrets.compare_digest(
                    authorization, f"Bearer {owner.bearer_token}"
                ):
                    self._send(401, {"error": "unauthorized"})
                    # A separately written POST body can still be in the socket.
                    # Closing with unread input may reset TCP and lose the 401.
                    # Reply first, then discard only a short, bounded tail. Never
                    # trust the declared length or parse a rejected request.
                    self.wfile.flush()
                    self._request_reader.discard_pending(
                        max_bytes=MAX_BODY_BYTES,
                        timeout_seconds=remaining_seconds(_REJECTED_POST_DRAIN_SECONDS),
                    )
                    return
                try:
                    if (
                        self.headers.get_all("Transfer-Encoding")
                        or len(self.headers.get_all("Content-Length", [])) != 1
                    ):
                        raise SignerError("request framing is invalid")
                    try:
                        length = int(self.headers.get("Content-Length", "-1"))
                    except ValueError as exc:
                        raise SignerError("request body is invalid") from exc
                    if length < 0 or length > MAX_BODY_BYTES:
                        raise SignerError("request body is invalid")
                    if (
                        self.headers.get("Content-Type", "").split(";", 1)[0].lower()
                        != "application/json"
                    ):
                        raise SignerError("request content type is invalid")
                    try:
                        body = self.rfile.read(length)
                    except OSError:
                        # A timed-out/reset request body must not reach dispatch or
                        # the generic 500 handler. Close without starting a reply,
                        # even if the socket timeout precedes the absolute budget.
                        self.close_connection = True
                        return
                    try:
                        if len(body) != length:
                            raise SignerError("request body is incomplete")
                        payload = strict_json_loads(body)
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise SignerError("request body is invalid") from exc
                    status, result = self._dispatch(self.path, payload)
                    self._send(status, result)
                except SignerError as exc:
                    status = (
                        409
                        if exc.code
                        in {
                            "nonce_conflict",
                            "request_conflict",
                            "broadcast_unknown",
                            "legacy_unbound",
                            "legacy_reconciliation_required",
                            "policy_budget_exhausted",
                            "upgrade_required",
                        }
                        else 400
                    )
                    error_body: dict[str, object] = {"error": str(exc), "code": exc.code}
                    if self.path == "/v2/transfer" and exc.tx_hash is not None:
                        error_body["tx_hash"] = exc.tx_hash
                    self._send(status, error_body)
                except Exception as exc:
                    request_id = secrets.token_hex(8)
                    route = self.path.split("?", 1)[0][:128]
                    _LOGGER.exception(
                        "signer request failed request_id=%s route=%s exception=%s",
                        request_id,
                        route,
                        type(exc).__name__,
                    )
                    self._send(
                        500,
                        {"error": "signer_internal_error", "request_id": request_id},
                    )

            def _dispatch(self, path: str, payload: object) -> tuple[int, dict[str, object]]:
                if not isinstance(payload, Mapping):
                    raise SignerError("request body is invalid")
                if path == "/migration-identity":
                    if set(payload) != {"signer_id", "challenge"}:
                        raise SignerError("identity request is invalid")
                    return 200, {
                        "signature": owner.engine.prove_identity(
                            payload["signer_id"], payload["challenge"]
                        )
                    }
                if path == "/v1/nonce":
                    if set(payload) != {"address", "chain_id"}:
                        raise SignerError("nonce request is invalid")
                    return 200, {
                        "nonce": owner.engine.nonce(payload["address"], payload["chain_id"])
                    }
                if path == "/v1/fee-quote":
                    if set(payload) != {"transfer"}:
                        raise SignerError("fee request is invalid")
                    gas, fee = owner.engine.fee_quote(parse_transfer(payload["transfer"]))
                    return 200, {"gas_limit": gas, "max_fee_per_gas": fee}
                if path in {"/v1/transfer", "/v2/transfer"}:
                    expected = {"request_id", "transfer"}
                    payment_id = None
                    if path == "/v2/transfer":
                        expected |= {"protocol_version", "payment_id"}
                        version = payload.get("protocol_version")
                        payment_id = payload.get("payment_id")
                        if (
                            type(version) is not int
                            or version != 2
                            or not isinstance(payment_id, str)
                        ):
                            raise SignerError(
                                "transfer protocol is invalid", code="upgrade_required"
                            )
                    if set(payload) != expected:
                        raise SignerError("transfer request is invalid")
                    result = owner.engine.transfer(
                        payload["request_id"], payment_id, parse_transfer(payload["transfer"])
                    )
                    return 200, {
                        "tx_hash": result.tx_hash,
                        "chain_id": result.chain_id,
                        "nonce": result.nonce,
                        "accepted_at": result.accepted_at,
                    }
                if path == "/v1/receipt":
                    if set(payload) != {"tx_hash", "chain_id"}:
                        raise SignerError("receipt request is invalid")
                    receipt = owner.engine.receipt(payload["tx_hash"], payload["chain_id"])
                    if receipt is None:
                        return 404, {"error": "receipt not found"}
                    return 200, {
                        "tx_hash": receipt.tx_hash,
                        "chain_id": receipt.chain_id,
                        "status": receipt.status,
                        "block_number": receipt.block_number,
                        "block_hash": receipt.block_hash,
                        "confirmations": receipt.confirmations,
                    }
                return 404, {"error": "route not found"}

            def _send(self, status: int, body: dict[str, object]) -> None:
                raw = json.dumps(body, separators=(",", ":")).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.connection.settimeout(remaining_seconds(SIGNER_REQUEST_SECONDS))
                self.end_headers()
                self.wfile.write(raw)

        return Handler


__all__ = [
    "ALLOWED_RPC_METHODS",
    "CHAIN_ID",
    "SignerEngine",
    "SignerError",
    "SignerHTTPServer",
    "SignerState",
    "parse_transfer",
]
