"""Independent, signer-owned business order approvals for Sepolia."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from noyra.core.types import canonical_json, content_hash
from noyra.wallet.execution import WalletUnsignedTransfer
from noyra.wallet.types import canonical_evm_address

_DOMAIN = "noyra/signer-order-approvals/v1"
MAX_APPROVED_ORDERS = 32
_ORDER_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_AMOUNT = re.compile(r"[1-9][0-9]{0,77}\Z")
_FIELDS = {
    "payment_id",
    "recipient",
    "amount",
    "max_gas_limit",
    "max_fee_per_gas",
    "not_before",
    "expires_at",
}


def approval_signing_message(unsigned_policy: Mapping[str, Any]) -> bytes:
    """Encode the reviewed policy and its approval set for an external issuer."""
    return canonical_json({"domain": _DOMAIN, "policy": dict(unsigned_policy)}).encode("utf-8")


def _hex(value: Any, length: int) -> bytes:
    if (
        not isinstance(value, str)
        or len(value) != length
        or re.fullmatch(r"[0-9a-f]+", value) is None
    ):
        raise ValueError("order approval encoding is invalid")
    return bytes.fromhex(value)


def _amount(value: Any) -> int:
    if not isinstance(value, str) or _AMOUNT.fullmatch(value) is None or int(value) >= 2**256:
        raise ValueError("order approval amount is invalid")
    return int(value)


@dataclass(frozen=True, slots=True)
class OrderApproval:
    recipient: str
    amount: int
    max_gas_limit: int
    max_fee_per_gas: int
    not_before: int
    expires_at: int
    digest: str


@dataclass(frozen=True, slots=True)
class OrderApprovalSet:
    audience: str
    orders: Mapping[str, OrderApproval]

    @classmethod
    def verify(cls, policy: dict[str, Any]) -> OrderApprovalSet:
        audience = policy["order_approval_audience"]
        _hex(audience, 32)
        public_key = Ed25519PublicKey.from_public_bytes(_hex(policy["order_approval_key"], 64))
        signature = _hex(policy["order_approval_signature"], 128)
        unsigned_policy = {
            key: value for key, value in policy.items() if key != "order_approval_signature"
        }
        try:
            public_key.verify(signature, approval_signing_message(unsigned_policy))
        except InvalidSignature as error:
            raise ValueError("order approval signature is invalid") from error
        rows = policy["approved_orders"]
        if not isinstance(rows, list) or len(rows) > MAX_APPROVED_ORDERS:
            raise ValueError("order approval list is invalid")
        orders: dict[str, OrderApproval] = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != _FIELDS:
                raise ValueError("order approval shape is invalid")
            payment_id, recipient = row["payment_id"], row["recipient"]
            if (
                not isinstance(payment_id, str)
                or _ORDER_ID.fullmatch(payment_id) is None
                or payment_id in orders
            ):
                raise ValueError("order approval identity is invalid")
            if not isinstance(recipient, str) or canonical_evm_address(recipient) != recipient:
                raise ValueError("order approval recipient is invalid")
            gas_limit, not_before, expires_at = (
                row["max_gas_limit"],
                row["not_before"],
                row["expires_at"],
            )
            if type(gas_limit) is not int or not 21_000 <= gas_limit <= 30_000_000:
                raise ValueError("order approval gas limit is invalid")
            if (
                type(not_before) is not int
                or type(expires_at) is not int
                or not 0 <= not_before < expires_at <= 253402300799
            ):
                raise ValueError("order approval validity window is invalid")
            orders[payment_id] = OrderApproval(
                recipient,
                _amount(row["amount"]),
                gas_limit,
                _amount(row["max_fee_per_gas"]),
                not_before,
                expires_at,
                content_hash(row),
            )
        return cls(audience, MappingProxyType(orders))

    def require(self, payment_id: str, transfer: WalletUnsignedTransfer, now: str) -> str:
        approval = self.orders.get(payment_id)
        timestamp = datetime.fromisoformat(now)
        if timestamp.utcoffset() is None:
            raise ValueError("order approval clock is invalid")
        if (
            approval is None
            or not approval.not_before <= timestamp.timestamp() < approval.expires_at
            or approval.recipient != transfer.to_address
            or approval.amount != int(transfer.value)
            or transfer.gas_limit > approval.max_gas_limit
            or int(transfer.max_fee_per_gas) > approval.max_fee_per_gas
        ):
            raise ValueError("order is outside independent approval")
        return approval.digest
