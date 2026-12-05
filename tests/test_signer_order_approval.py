from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Thread
from typing import Any
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from eth_account import Account

from noyra.core.types import canonical_json, content_hash
from noyra.signer_order_approval import approval_signing_message
from noyra.signer_policy import SignerPolicy
from noyra.signer_service import (
    SignerEngine,
    SignerError,
    SignerHTTPServer,
    SignerState,
    parse_transfer,
)
from test_signer_policy_budget import APRIL, MARCH, NonceRPC
from test_signer_service import (
    TOKEN,
    native_transfer,
    policy_for_tests,
    policy_payload_for_tests,
    post_json,
)

AUDIENCE = "12" * 16
REQUEST = "order:attempt:1"
ISSUED = int(datetime.fromisoformat(MARCH).timestamp())


def approval(**updates: object) -> dict[str, object]:
    transfer = native_transfer()
    return {
        "payment_id": "order",
        "recipient": transfer.to_address,
        "amount": transfer.value,
        "max_gas_limit": transfer.gas_limit,
        "max_fee_per_gas": transfer.max_fee_per_gas,
        "not_before": ISSUED - 1,
        "expires_at": ISSUED + 1,
    } | updates


def signed_payload(
    issuer: Ed25519PrivateKey, orders: list[dict[str, object]], **changes: object
) -> dict[str, Any]:
    policy = policy_payload_for_tests(changes={"policy_version": 2, **changes})
    policy.update(
        schema_version=2,
        order_approval_audience=AUDIENCE,
        order_approval_key=issuer.public_key().public_bytes_raw().hex(),
        approved_orders=orders,
    )
    policy["order_approval_signature"] = issuer.sign(approval_signing_message(policy)).hex()
    return policy


def load(policy: dict[str, Any]) -> SignerPolicy:
    return SignerPolicy.from_json(canonical_json(policy), expected_signer_id="staging-signer-01")


def make_engine(
    state: SignerState, policy: SignerPolicy, rpc: NonceRPC, clock: Mock
) -> SignerEngine:
    return SignerEngine(
        account=Account.from_key("0x" + "11" * 32),
        signer_id="staging-signer-01",
        rpc=rpc,
        state=state,
        policy=policy,
        clock=clock,
    )


@pytest.mark.parametrize("change", ["wrong_signature", "order", "audience", "revision", "cap"])
def test_configuration_needs_independent_signature(change: str) -> None:
    issuer = Ed25519PrivateKey.generate()
    payload = signed_payload(issuer, [approval()])
    if change == "wrong_signature":
        payload["order_approval_signature"] = Ed25519PrivateKey.generate().sign(b"test").hex()
    elif change == "order":
        payload["approved_orders"][0]["amount"] = "1001"
    elif change == "audience":
        payload["order_approval_audience"] = "ab" * 16
    elif change == "revision":
        payload["policy_version"] += 1
    else:
        payload["max_single_amount"] = "100000"
    with pytest.raises(ValueError, match="signer policy is invalid"):
        load(payload)


@pytest.mark.parametrize(
    "changes", [{"expires_at": True}, {"payment_id": "x:attempt:1"}, {"amount": "01"}]
)
def test_signed_malformed_order_is_rejected(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="signer policy is invalid"):
        load(signed_payload(Ed25519PrivateKey.generate(), [approval(**changes)]))


def test_duplicate_order_approvals_are_rejected() -> None:
    with pytest.raises(ValueError, match="signer policy is invalid"):
        load(signed_payload(Ed25519PrivateKey.generate(), [approval(), approval()]))


@pytest.mark.parametrize(
    "change",
    ["order", "recipient", "amount", "gas", "fee", "expired", "early", "expired-at-reservation"],
)
def test_order_must_match_approval_before_signing(tmp_path: Path, change: str) -> None:
    payload = native_transfer().model_dump(mode="json")
    issuer = Ed25519PrivateKey.generate()
    entry = approval()
    order_id = "order"
    clock = Mock(return_value=MARCH)
    if change == "order":
        order_id = "other"
    elif change == "recipient":
        payload["to_address"] = "0xb5ac3ebb4fd1be6561d0f56dcb2c4a114c98d5af"
    elif change == "amount":
        payload["value"] = "1001"
    elif change == "gas":
        payload["gas_limit"] = 22_000
    elif change == "fee":
        payload["max_fee_per_gas"] = "2000000001"
    elif change == "expired":
        entry["expires_at"] = ISSUED
    elif change == "early":
        entry["not_before"], entry["expires_at"] = ISSUED + 1, ISSUED + 2
    else:
        clock.side_effect = [MARCH, MARCH, APRIL]
    policy = load(signed_payload(issuer, [entry]))
    with closing(SignerState.open(tmp_path / "signer.sqlite3")) as state:
        rpc = NonceRPC()
        engine = make_engine(state, policy, rpc, clock)
        with pytest.raises(SignerError) as error:
            engine.transfer(f"{order_id}:attempt:1", order_id, parse_transfer(payload))
        assert error.value.code == "order_approval_denied"
        assert state.connection.execute("SELECT COUNT(*) FROM signer_requests").fetchone()[0] == 0
        assert rpc.sent_raw_transactions == []
        if change != "expired-at-reservation":
            assert rpc.calls == []


def test_revocation_after_approval_keeps_unknown_result_and_budget(tmp_path: Path) -> None:
    path = tmp_path / "signer.sqlite3"
    issuer = Ed25519PrivateKey.generate()
    policy = load(signed_payload(issuer, [approval(), approval(payment_id="next")]))
    rpc = NonceRPC()
    rpc.raise_after_send = TimeoutError()
    with closing(SignerState.open(path)) as state:
        engine = make_engine(state, policy, rpc, Mock(return_value=MARCH))
        with pytest.raises(SignerError, match="broadcast unknown"):
            engine.transfer(REQUEST, "order", native_transfer())
    revoked = load(signed_payload(issuer, [], policy_version=3))
    with closing(SignerState.open(path)) as state:
        engine = make_engine(state, revoked, rpc, Mock(return_value=MARCH))
        with pytest.raises(SignerError) as replay:
            engine.transfer("order:attempt:2", "order", native_transfer())
        assert replay.value.code == "broadcast_unknown"
        assert replay.value.tx_hash == rpc.sent_raw_transactions[0]
        rpc.nonce = 1
        with pytest.raises(SignerError) as new:
            engine.transfer("next:attempt:1", "next", native_transfer(nonce=1))
        assert new.value.code == "order_approval_denied"
        with pytest.raises(ValueError, match="higher version"):
            make_engine(state, policy, rpc, Mock(return_value=MARCH))
        with pytest.raises(ValueError, match="cannot be disabled"):
            make_engine(state, policy_for_tests(changes={"policy_version": 4}), rpc, Mock())
        row = state.connection.execute(
            "SELECT status, policy_version, order_approval_digest "
            "FROM signer_payment_authorizations"
        ).fetchone()
        assert tuple(row) == ("unknown", 2, content_hash(approval()))
        assert len(rpc.sent_raw_transactions) == 1


def test_older_signer_write_without_approval_cannot_consume_a_new_order(tmp_path: Path) -> None:
    path = tmp_path / "signer.sqlite3"
    policy = load(signed_payload(Ed25519PrivateKey.generate(), [approval()]))
    with closing(SignerState.open(path)) as state:
        state.bind_policy(policy)
        with (
            closing(sqlite3.connect(path)) as old_connection,
            pytest.raises(sqlite3.IntegrityError, match="independent order approval required"),
            old_connection,
        ):
            old_connection.execute(
                "INSERT INTO signer_payment_authorizations "
                "(payment_id,request_id,transfer_hash,"
                "transfer_json,authorized_at,daily_period,monthly_period,exposure,policy_digest,"
                "policy_version,status) VALUES (?,?,?,?,?,?,?,?,?,?,'pending')",
                (
                    "order",
                    REQUEST,
                    "digest",
                    "{}",
                    MARCH,
                    "2026-03-31",
                    "2026-03",
                    "1",
                    policy.digest,
                    2,
                ),
            )
            old_connection.execute(
                "INSERT INTO signer_requests (payment_id,request_id,transfer_hash,status,"
                "chain_id,nonce,gas_limit,max_fee_per_gas) VALUES (?,?,?,'pending',?,?,?,?)",
                ("order", REQUEST, "digest", policy.chain_id, 0, 21_000, "1"),
            )
        assert (
            state.connection.execute(
                "SELECT COUNT(*) FROM signer_payment_authorizations"
            ).fetchone()[0]
            == 0
        )


def test_strict_policy_accepts_one_order_and_original_result_can_be_replayed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "signer.sqlite3"
    policy = load(signed_payload(Ed25519PrivateKey.generate(), [approval()]))
    rpc = NonceRPC()
    with closing(SignerState.open(path)) as state:
        engine = make_engine(state, policy, rpc, Mock(return_value=MARCH))
        prior = engine.transfer(REQUEST, "order", native_transfer())
    with closing(SignerState.open(path)) as state:
        engine = make_engine(state, policy, rpc, Mock(return_value=APRIL))
        assert engine.transfer("order:attempt:2", "order", native_transfer()) == prior
        assert engine.transfer(REQUEST, None, native_transfer()) == prior
        assert len(rpc.sent_raw_transactions) == 1


def test_approved_order_uses_existing_v2_http_protocol(tmp_path: Path) -> None:
    policy = load(signed_payload(Ed25519PrivateKey.generate(), [approval()]))
    rpc = NonceRPC()
    with closing(SignerState.open(tmp_path / "signer.sqlite3")) as state:
        engine = make_engine(state, policy, rpc, Mock(return_value=MARCH))
        with SignerHTTPServer(engine, bearer_token=TOKEN, port=0) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                payload = {
                    "protocol_version": 2,
                    "request_id": "other:attempt:1",
                    "payment_id": "other",
                    "transfer": native_transfer().model_dump(mode="json"),
                }
                denied = post_json(server, "/v2/transfer", payload, TOKEN)
                assert denied.status_code == 400
                assert denied.json()["code"] == "order_approval_denied"
                assert not rpc.calls
                payload.update(request_id=REQUEST, payment_id="order")
                accepted = post_json(server, "/v2/transfer", payload, TOKEN)
                assert accepted.status_code == 200
                assert rpc.sent_raw_transactions == [accepted.json()["tx_hash"]]
            finally:
                server.shutdown()
                worker.join(timeout=5)
