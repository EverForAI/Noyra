"""Strict signer-owned transfer policy for the self-hosted testnet signer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from noyra.core.types import canonical_json, content_hash, strict_json_loads
from noyra.signer_order_approval import OrderApprovalSet
from noyra.wallet.execution import WalletUnsignedTransfer
from noyra.wallet.types import canonical_evm_address

CHAIN_ID = 11_155_111
MAX_POLICY_CREDENTIAL_BYTES = 32 * 1024
_MAX_UINT256 = 2**256 - 1
_MAX_POLICY_RECIPIENTS = 256
_MAX_ORDER_COUNT = 1_000_000
_AMOUNT = re.compile(r"(?:0|[1-9][0-9]{0,77})\Z")


@dataclass(frozen=True, slots=True)
class SignerPolicy:
    """Immutable host-managed limits and optional independently signed orders."""

    enabled: bool
    policy_version: int
    signer_id: str
    chain_id: int
    source_address: str
    allowed_recipient_addresses: frozenset[str]
    max_single_amount: str
    max_daily_exposure: str
    max_monthly_exposure: str
    max_daily_order_count: int
    max_monthly_order_count: int
    max_gas_limit: int
    max_fee_per_gas: str
    digest: str
    order_approvals: OrderApprovalSet | None = None

    @classmethod
    def from_json(
        cls,
        raw: str,
        *,
        expected_signer_id: str,
        expected_chain_id: int = CHAIN_ID,
    ) -> SignerPolicy:
        try:
            payload = strict_json_loads(raw)
            fields = {
                "schema_version",
                "enabled",
                "policy_version",
                "signer_id",
                "chain_id",
                "source_address",
                "allowed_recipient_addresses",
                "max_single_amount",
                "max_daily_exposure",
                "max_monthly_exposure",
                "max_daily_order_count",
                "max_monthly_order_count",
                "max_gas_limit",
                "max_fee_per_gas",
            }
            if not isinstance(payload, dict):
                raise ValueError("field set")
            schema_version = payload.get("schema_version")
            if type(schema_version) is not int or schema_version not in (1, 2):
                raise ValueError("schema version")
            if schema_version == 2:
                fields |= {
                    "approved_orders",
                    "order_approval_audience",
                    "order_approval_key",
                    "order_approval_signature",
                }
            if set(payload) != fields or canonical_json(payload) != raw:
                raise ValueError("noncanonical policy")
            enabled = payload["enabled"]
            if type(enabled) is not bool:
                raise ValueError("enabled")
            policy_version = payload["policy_version"]
            if type(policy_version) is not int or not 1 <= policy_version <= _MAX_ORDER_COUNT:
                raise ValueError("policy version")
            signer_id = payload["signer_id"]
            if (
                not isinstance(signer_id, str)
                or not signer_id
                or len(signer_id) > 128
                or signer_id != expected_signer_id
            ):
                raise ValueError("signer id")
            chain_id = payload["chain_id"]
            if type(chain_id) is not int or chain_id != expected_chain_id or chain_id != CHAIN_ID:
                raise ValueError("chain id")
            source_address = _canonical_address(payload["source_address"])
            recipients_value = payload["allowed_recipient_addresses"]
            if (
                not isinstance(recipients_value, list)
                or len(recipients_value) > _MAX_POLICY_RECIPIENTS
                or (enabled and not recipients_value)
            ):
                raise ValueError("recipients")
            recipients = tuple(_canonical_address(item) for item in recipients_value)
            if len(set(recipients)) != len(recipients) or source_address in recipients:
                raise ValueError("recipient duplicates or source")
            limits = {
                key: _positive_amount(payload[key], key)
                for key in (
                    "max_single_amount",
                    "max_daily_exposure",
                    "max_monthly_exposure",
                    "max_fee_per_gas",
                )
            }
            if int(limits["max_single_amount"]) > int(limits["max_daily_exposure"]):
                raise ValueError("single limit exceeds daily limit")
            if int(limits["max_daily_exposure"]) > int(limits["max_monthly_exposure"]):
                raise ValueError("daily limit exceeds monthly limit")
            daily_count = _positive_count(payload["max_daily_order_count"], "daily order count")
            monthly_count = _positive_count(
                payload["max_monthly_order_count"], "monthly order count"
            )
            if daily_count > monthly_count:
                raise ValueError("daily count exceeds monthly count")
            gas_limit = payload["max_gas_limit"]
            if type(gas_limit) is not int or not 21_000 <= gas_limit <= 30_000_000:
                raise ValueError("gas limit")
            return cls(
                enabled=enabled,
                policy_version=policy_version,
                signer_id=signer_id,
                chain_id=chain_id,
                source_address=source_address,
                allowed_recipient_addresses=frozenset(recipients),
                max_single_amount=limits["max_single_amount"],
                max_daily_exposure=limits["max_daily_exposure"],
                max_monthly_exposure=limits["max_monthly_exposure"],
                max_daily_order_count=daily_count,
                max_monthly_order_count=monthly_count,
                max_gas_limit=gas_limit,
                max_fee_per_gas=limits["max_fee_per_gas"],
                digest=content_hash(payload),
                order_approvals=OrderApprovalSet.verify(payload) if schema_version == 2 else None,
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("signer policy is invalid") from error

    def exposure(self, transfer: WalletUnsignedTransfer) -> int:
        if not self.enabled:
            raise ValueError("signer policy is disabled")
        if (
            transfer.chain_id != self.chain_id
            or transfer.asset_type != "native"
            or transfer.contract_address is not None
            or transfer.data != "0x"
            or transfer.source_address != self.source_address
            or transfer.to_address not in self.allowed_recipient_addresses
            or int(transfer.value) > int(self.max_single_amount)
            or transfer.gas_limit > self.max_gas_limit
            or int(transfer.max_fee_per_gas) > int(self.max_fee_per_gas)
        ):
            raise ValueError("transfer denied by signer policy")
        return int(transfer.value) + transfer.gas_limit * int(transfer.max_fee_per_gas)


def _canonical_address(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("address")
    canonical = canonical_evm_address(value)
    if value != canonical:
        raise ValueError("noncanonical address")
    return canonical


def _positive_amount(value: Any, label: str) -> str:
    if not isinstance(value, str) or _AMOUNT.fullmatch(value) is None:
        raise ValueError(label)
    amount = int(value)
    if amount <= 0 or amount > _MAX_UINT256:
        raise ValueError(label)
    return value


def _positive_count(value: Any, label: str) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_ORDER_COUNT:
        raise ValueError(label)
    return value


__all__ = ["CHAIN_ID", "SignerPolicy"]
