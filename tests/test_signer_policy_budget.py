"""Signer policy checks using temporary databases and a synthetic RPC."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from eth_account import Account

from noyra.core.types import canonical_json
from noyra.signer_policy import SignerPolicy
from noyra.signer_service import (
    SignerEngine,
    SignerError,
    SignerState,
    _transfer_hash,
    parse_transfer,
)
from test_signer_service import (
    ADDRESS,
    CHAIN_ID,
    FakeRPC,
    native_transfer,
    policy_for_tests,
    policy_payload_for_tests,
    valid_transfer_payload,
)

EXPOSURE = 1000 + 21_000 * 2_000_000_000
MARCH = "2026-03-31T23:59:00+00:00"
APRIL = "2026-04-01T00:01:00+00:00"


class NonceRPC(FakeRPC):
    def __init__(self, nonce: int = 0) -> None:
        super().__init__()
        self.nonce = nonce
        self.calls: list[str] = []

    def call(self, method: str, params: list[object]) -> object:
        self.calls.append(method)
        if method == "eth_getTransactionCount":
            return hex(self.nonce)
        return super().call(method, params)


def make_engine(
    state: SignerState, rpc: NonceRPC, clock: Mock, **policy_changes: object
) -> SignerEngine:
    return SignerEngine(
        account=Account.from_key("0x" + "11" * 32),
        signer_id="staging-signer-01",
        rpc=rpc,
        state=state,
        policy=policy_for_tests(changes=policy_changes),
        clock=clock,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": True},
        {"schema_version": 2},
        {"extra": "no"},
        {"chain_id": 1},
        {"signer_id": "other"},
        {"max_single_amount": "0"},
        {"allowed_recipient_addresses": []},
        {"allowed_recipient_addresses": ["*"]},
        {"allowed_recipient_addresses": [ADDRESS]},
        {"allowed_recipient_addresses": ["0x" + "2" * 40] * 2},
        {"max_daily_order_count": True},
        {"max_gas_limit": 20_999},
    ],
)
def test_invalid_explicit_policy_fails_closed(changes: dict[str, object]) -> None:
    raw = canonical_json(policy_payload_for_tests(changes=changes))
    with pytest.raises(ValueError, match="signer policy is invalid"):
        SignerPolicy.from_json(raw, expected_signer_id="staging-signer-01")


@pytest.mark.parametrize(
    "changes, envelope",
    [
        ({"enabled": False}, {}),
        ({}, {"to_address": "0x" + "3" * 40}),
        ({"max_single_amount": "999"}, {}),
        ({}, {"gas_limit": 100_001}),
        ({}, {"max_fee_per_gas": "5000000001"}),
        ({}, {"source_address": "0x" + "3" * 40}),
        ({}, {"chain_id": 1}),
    ],
)
def test_deny_unapproved_transfer_before_any_rpc_or_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, object],
    envelope: dict[str, object],
) -> None:
    state = SignerState.open(tmp_path / "signer.sqlite3")
    try:
        rpc = NonceRPC()
        engine = make_engine(state, rpc, Mock(return_value=MARCH), **changes)
        signing = Mock(side_effect=AssertionError("must deny before signing"))
        monkeypatch.setattr(engine, "_sign", signing)
        with pytest.raises(SignerError):
            engine.transfer(
                "order:attempt:1", "order", parse_transfer(valid_transfer_payload() | envelope)
            )
        signing.assert_not_called()
        assert rpc.calls == []
        assert state.connection.execute("SELECT COUNT(*) FROM signer_requests").fetchone()[0] == 0
    finally:
        state.close()


@pytest.mark.parametrize(
    "changes, same_month_time",
    [
        ({"max_daily_exposure": str(EXPOSURE)}, MARCH),
        ({"max_daily_order_count": 1}, MARCH),
        (
            {"max_monthly_exposure": str(EXPOSURE), "max_daily_exposure": str(EXPOSURE)},
            "2026-03-30T12:00:00+00:00",
        ),
        ({"max_monthly_order_count": 1, "max_daily_order_count": 1}, "2026-03-30T12:00:00+00:00"),
    ],
)
def test_period_budget_caps_persist_across_restart_with_exact_boundaries(
    tmp_path: Path,
    changes: dict[str, object],
    same_month_time: str,
) -> None:
    path = tmp_path / "signer.sqlite3"
    clock = Mock(return_value=same_month_time)
    rpc = NonceRPC()
    options = {"max_single_amount": "1000", **changes}
    state = SignerState.open(path)
    try:
        engine = make_engine(state, rpc, clock, **options)
        first = engine.transfer("order:attempt:1", "order", native_transfer())
        assert engine.transfer("order:attempt:1", None, native_transfer()) == first
        assert engine.transfer("order:attempt:2", "order", native_transfer()) == first
    finally:
        state.close()
    state = SignerState.open(path)
    try:
        engine = make_engine(state, rpc, clock, **options)
        rpc.nonce = 1
        # Still March UTC, regardless of the timestamp's local date.
        clock.return_value = "2026-04-01T01:59:00+02:00"
        with pytest.raises(SignerError) as error:
            engine.transfer("next:attempt:1", "next", native_transfer(nonce=1))
        assert error.value.code == "policy_budget_exhausted"
        assert len(rpc.sent_raw_transactions) == 1
        clock.return_value = APRIL
        engine.transfer("next:attempt:1", "next", native_transfer(nonce=1))
        assert len(rpc.sent_raw_transactions) == 2
    finally:
        state.close()


@pytest.mark.parametrize("failure", [TimeoutError, KeyboardInterrupt])
def test_uncertain_send_preserves_exposure_after_restart_and_month_rollover(
    tmp_path: Path,
    failure: type[BaseException],
) -> None:
    path = tmp_path / "signer.sqlite3"
    clock = Mock(return_value=MARCH)
    rpc = NonceRPC()
    options = dict(max_single_amount="1000", max_daily_exposure=str(EXPOSURE))
    state = SignerState.open(path)
    try:
        engine = make_engine(state, rpc, clock, **options)
        rpc.raise_after_send = failure()
        with pytest.raises(KeyboardInterrupt if failure is KeyboardInterrupt else SignerError):
            engine.transfer("order:attempt:1", "order", native_transfer())
    finally:
        state.close()
    state = SignerState.open(path)
    try:
        engine = make_engine(state, rpc, clock, **options)
        clock.return_value = APRIL
        rpc.raise_after_send = None
        with pytest.raises(SignerError) as error:
            engine.transfer("order:attempt:2", "order", native_transfer())
        assert error.value.code == "broadcast_unknown"
        assert error.value.tx_hash == rpc.sent_raw_transactions[0]
        rpc.nonce = 1
        with pytest.raises(SignerError) as error:
            engine.transfer("next:attempt:1", "next", native_transfer(nonce=1))
        assert error.value.code == "policy_budget_exhausted"
        assert len(rpc.sent_raw_transactions) == 1
    finally:
        state.close()


def test_concurrent_connections_share_last_budget_slot(tmp_path: Path) -> None:
    path = tmp_path / "signer.sqlite3"
    start = Barrier(2)
    with ExitStack() as stack:
        states = [SignerState.open(path), SignerState.open(path)]
        for state in states:
            stack.callback(state.close)
        rpcs = [NonceRPC(nonce) for nonce in range(2)]
        engines = [
            make_engine(state, rpc, Mock(return_value=MARCH), max_daily_order_count=1)
            for state, rpc in zip(states, rpcs, strict=True)
        ]

        def reserve(nonce: int) -> str:
            start.wait(timeout=5)
            try:
                engines[nonce].transfer(
                    f"order-{nonce}:attempt:1", f"order-{nonce}", native_transfer(nonce=nonce)
                )
            except SignerError as error:
                return error.code
            return "sent"

        with ThreadPoolExecutor(max_workers=2) as workers:
            assert sorted(workers.map(reserve, (0, 1))) == ["policy_budget_exhausted", "sent"]
        assert sum(len(rpc.sent_raw_transactions) for rpc in rpcs) == 1


def test_preflight_rejection_writes_no_budget_and_policy_change_keeps_usage(tmp_path: Path) -> None:
    state = SignerState.open(tmp_path / "signer.sqlite3")
    clock = Mock(return_value=MARCH)
    rpc = NonceRPC(nonce=1)
    try:
        earlier = make_engine(state, rpc, clock)
        with pytest.raises(SignerError, match="nonce conflict"):
            earlier.transfer("order:attempt:1", "order", native_transfer())
        assert (
            state.connection.execute(
                "SELECT COUNT(*) FROM signer_payment_authorizations"
            ).fetchone()[0]
            == 0
        )
        rpc.nonce = 0
        earlier.transfer("order:attempt:1", "order", native_transfer())
        current = make_engine(state, rpc, clock, policy_version=2, max_daily_order_count=1)
        with pytest.raises(SignerError, match="policy has changed"):
            earlier.transfer("next:attempt:1", "next", native_transfer(nonce=1))
        rpc.nonce = 1
        with pytest.raises(SignerError, match="budget is exhausted"):
            current.transfer("next:attempt:1", "next", native_transfer(nonce=1))
        assert len(rpc.sent_raw_transactions) == 1
    finally:
        state.close()


@pytest.mark.parametrize("status", ["broadcast", "unknown"])
def test_legacy_history_is_preserved_or_blocks_new_authorization(
    tmp_path: Path, status: str
) -> None:
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as legacy:
        legacy.execute(
            "CREATE TABLE signer_requests (request_id TEXT PRIMARY KEY, transfer_hash TEXT, "
            "status TEXT, tx_hash TEXT, chain_id INTEGER, nonce INTEGER, gas_limit INTEGER, "
            "max_fee_per_gas TEXT, accepted_at TEXT, transfer_json TEXT)"
        )
        legacy.execute(
            "INSERT INTO signer_requests VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "old:attempt:1",
                _transfer_hash(native_transfer()),
                status,
                "0x" + "12" * 32,
                CHAIN_ID,
                0,
                21000,
                "2000000000",
                MARCH if status == "broadcast" else None,
                canonical_json(valid_transfer_payload()),
            ),
        )
    for _ in range(2):
        state = SignerState.open(path)
        try:
            rpc = NonceRPC(nonce=1)
            engine = make_engine(state, rpc, Mock(return_value=MARCH), max_daily_order_count=1)
            if status == "broadcast":
                assert (
                    engine.transfer("old:attempt:2", "old", native_transfer()).tx_hash
                    == "0x" + "12" * 32
                )
                expected = "policy_budget_exhausted"
            else:
                with pytest.raises(SignerError, match="broadcast unknown"):
                    engine.transfer("old:attempt:1", None, native_transfer())
                expected = "legacy_reconciliation_required"
            with pytest.raises(SignerError) as error:
                engine.transfer("new:attempt:1", "new", native_transfer(nonce=1))
            assert error.value.code == expected
            assert rpc.sent_raw_transactions == []
            with (
                pytest.raises(sqlite3.IntegrityError, match="authorization required"),
                state.connection,
            ):
                state.connection.execute(
                    "INSERT INTO signer_requests(request_id,transfer_hash,status) "
                    "VALUES ('old-binary','synthetic','pending')"
                )
        finally:
            state.close()


def test_inconsistent_budget_history_preserves_replay_and_blocks_new_payment(
    tmp_path: Path,
) -> None:
    path = tmp_path / "signer.sqlite3"
    state = SignerState.open(path)
    clock = Mock(return_value=MARCH)
    rpc = NonceRPC()
    try:
        engine = make_engine(state, rpc, clock)
        sent = engine.transfer("order:attempt:1", "order", native_transfer())
        with state.connection:
            state.connection.execute("UPDATE signer_payment_authorizations SET exposure='1'")
    finally:
        state.close()
    state = SignerState.open(path)
    try:
        engine = make_engine(state, rpc, clock)
        assert engine.transfer("order:attempt:1", None, native_transfer()) == sent
        with pytest.raises(SignerError) as error:
            engine.transfer("next:attempt:1", "next", native_transfer(nonce=1))
        assert error.value.code == "legacy_reconciliation_required"
        assert len(rpc.sent_raw_transactions) == 1
    finally:
        state.close()
