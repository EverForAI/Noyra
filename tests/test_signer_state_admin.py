from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from noyra import __main__
from noyra.core.types import canonical_json, strict_json_loads
from noyra.signer_service import SignerError, SignerState, _transfer_hash
from noyra.signer_state_admin import preflight, reconcile
from test_signer_policy_budget import APRIL, EXPOSURE, MARCH, NonceRPC, make_engine
from test_signer_service import (
    ADDRESS,
    CHAIN_ID,
    native_transfer,
    policy_for_tests,
    policy_payload_for_tests,
    valid_transfer_payload,
)

REQUEST = "example:attempt:1"
TX_HASH = "0x" + "12" * 32
BLOCK = "0x" + "ab" * 32
REFERENCE = "case-42"


class FinalizedRPC:
    def __init__(self, tx_hash: str = TX_HASH) -> None:
        transfer = native_transfer()
        self.tx_hash = tx_hash
        self.chain_id = hex(CHAIN_ID)
        self.receipt: dict[str, object] | None = {
            "transactionHash": tx_hash,
            "status": "0x1",
            "blockNumber": "0x5",
            "blockHash": BLOCK,
        }
        self.tx = {
            "hash": tx_hash,
            "from": ADDRESS,
            "to": transfer.to_address,
            "chainId": hex(CHAIN_ID),
            "nonce": "0x0",
            "value": hex(int(transfer.value)),
            "input": "0x",
            "blockNumber": "0x5",
            "blockHash": BLOCK,
            "gas": hex(transfer.gas_limit),
            "gasPrice": hex(int(transfer.max_fee_per_gas)),
        }
        self.finalized: dict[str, str] | None = {"number": "0x5", "hash": BLOCK}
        self.canonical = BLOCK

    def call(self, method: str, params: list[object]) -> object:
        if method == "eth_chainId":
            assert params == []
            return self.chain_id
        if method == "eth_getTransactionReceipt":
            assert params == [self.tx_hash]
            return self.receipt
        if method == "eth_getTransactionByHash":
            assert params == [self.tx_hash]
            return self.tx
        if method == "eth_getBlockByNumber":
            if params == ["finalized", False]:
                return self.finalized
            assert params == ["0x5", False]
            return {"number": "0x5", "hash": self.canonical}
        raise AssertionError(f"unexpected reconciliation operation {method}")


def legacy_history(path: Path, *, with_envelope: bool = True) -> None:
    transfer = native_transfer()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE signer_requests (request_id TEXT PRIMARY KEY, transfer_hash TEXT, "
            "status TEXT, tx_hash TEXT, chain_id INTEGER, nonce INTEGER, gas_limit INTEGER, "
            "max_fee_per_gas TEXT, accepted_at TEXT, transfer_json TEXT)"
        )
        db.execute(
            "INSERT INTO signer_requests VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                REQUEST,
                _transfer_hash(transfer),
                "unknown",
                TX_HASH,
                CHAIN_ID,
                0,
                transfer.gas_limit,
                transfer.max_fee_per_gas,
                None,
                canonical_json(valid_transfer_payload()) if with_envelope else None,
            ),
        )


def prepare_legacy(path: Path, *, with_envelope: bool = True) -> None:
    legacy_history(path, with_envelope=with_envelope)
    state = SignerState.open(path)
    try:
        state.bind_policy(policy_for_tests())
        assert state.signing_blocked()
    finally:
        state.close()


def apply(path: Path, rpc: FinalizedRPC, *, tx_hash: str = TX_HASH) -> dict[str, object]:
    return reconcile(
        path,
        policy_for_tests(),
        rpc,
        request_id=REQUEST,
        tx_hash=tx_hash,
        review_reference=REFERENCE,
        clock=lambda: APRIL,
    )


def test_preflight_reports_legacy_block_without_writing_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "signer snapshot #% sqlite"
    legacy_history(path)
    fingerprint = hashlib.sha256(path.read_bytes()).digest()
    report = preflight(path, policy_for_tests())
    assert report == {
        "policy_enabled": True,
        "independent_order_approval_required": False,
        "budget_history_consistent": True,
        "history_blocks_transfers": True,
        "new_transfers_permitted_by_policy_and_history": False,
        "request_count": 1,
        "unlinked_legacy_count": 1,
        "uncertain_count": 1,
    }
    assert hashlib.sha256(path.read_bytes()).digest() == fingerprint
    assert list(tmp_path.iterdir()) == [path]


def test_preflight_requires_standalone_snapshot_and_reads_a_vacuum_copy(tmp_path: Path) -> None:
    path = tmp_path / "active.sqlite3"
    snapshot = tmp_path / "copy.sqlite3"
    state = SignerState.open(path)
    try:
        state.bind_policy(policy_for_tests())
        with pytest.raises(SignerError, match="standalone"):
            preflight(path, policy_for_tests())
        engine = make_engine(state, NonceRPC(), Mock(return_value=MARCH))
        engine.transfer(REQUEST, "example", native_transfer())
        state.connection.execute("VACUUM INTO ?", (str(snapshot),))
        result = preflight(snapshot, policy_for_tests())
        assert result["request_count"] == 1
        assert result["new_transfers_permitted_by_policy_and_history"]
    finally:
        state.close()


@pytest.mark.parametrize("chain_status", [0, 1])
def test_legacy_finalized_recovery_keeps_exposure_and_audits_once(
    tmp_path: Path,
    chain_status: int,
) -> None:
    path = tmp_path / "legacy.sqlite3"
    prepare_legacy(path)
    rpc = FinalizedRPC()
    assert rpc.receipt is not None
    rpc.receipt["status"] = hex(chain_status)
    result = apply(path, rpc)
    assert result["legacy_charged_at_review"]
    assert result["chain_status"] == chain_status
    assert not result["history_blocked_after_review"]
    rpc.receipt = None
    assert apply(path, rpc) == result
    state = SignerState.open(path)
    try:
        assert not state.signing_blocked()
        row = state.connection.execute("SELECT * FROM signer_payment_authorizations").fetchone()
        assert (row["exposure"], row["authorized_at"], row["status"]) == (
            str(EXPOSURE),
            APRIL,
            "broadcast",
        )
        audit = state.connection.execute("SELECT * FROM signer_reconciliation_audit").fetchall()
        assert len(audit) == 1 and audit[0]["review_reference"] == REFERENCE
        assert strict_json_loads(audit[0]["result_json"]) == result
        engine = make_engine(
            state, NonceRPC(1), Mock(return_value=APRIL), policy_version=2, max_daily_order_count=1
        )
        with pytest.raises(SignerError, match="budget is exhausted"):
            engine.transfer("next:attempt:1", "next", native_transfer(nonce=1))
    finally:
        state.close()


def test_reconcile_modern_unknown_preserves_original_reservation_time(tmp_path: Path) -> None:
    path = tmp_path / "modern.sqlite3"
    state = SignerState.open(path)
    rpc = NonceRPC()
    rpc.raise_after_send = TimeoutError()
    try:
        engine = make_engine(state, rpc, Mock(return_value=MARCH))
        with pytest.raises(SignerError, match="broadcast unknown"):
            engine.transfer(REQUEST, "example", native_transfer())
    finally:
        state.close()
    tx_hash = rpc.sent_raw_transactions[0]
    result = apply(path, FinalizedRPC(tx_hash), tx_hash=tx_hash)
    assert not result["legacy_charged_at_review"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT authorized_at, daily_period, exposure, status "
            "FROM signer_payment_authorizations"
        ).fetchone() == (MARCH, "2026-03-31", str(EXPOSURE), "broadcast")


@pytest.mark.parametrize(
    "problem",
    ["missing-receipt", "no-finality", "nonfinal", "reorg", "gas", "wrong-chain", "no-envelope"],
)
def test_reconcile_rejects_incomplete_or_inconsistent_evidence_without_mutation(
    tmp_path: Path,
    problem: str,
) -> None:
    path = tmp_path / "legacy.sqlite3"
    prepare_legacy(path, with_envelope=problem != "no-envelope")
    rpc = FinalizedRPC()
    if problem == "missing-receipt":
        rpc.receipt = None
    elif problem == "no-finality":
        rpc.finalized = None
    elif problem == "nonfinal":
        rpc.finalized = {"number": "0x4", "hash": BLOCK}
    elif problem == "reorg":
        rpc.canonical = "0x" + "cd" * 32
    elif problem == "gas":
        rpc.tx["gas"] = "0x5209"
    elif problem == "wrong-chain":
        rpc.chain_id = "0x1"
    with pytest.raises((SignerError, TypeError)):
        apply(path, rpc)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT status,payment_id FROM signer_requests").fetchone() == (
            "unknown",
            None,
        )
        assert db.execute("SELECT COUNT(*) FROM signer_payment_authorizations").fetchone()[0] == 0
        assert (
            db.execute(
                "SELECT name FROM sqlite_master WHERE name='signer_reconciliation_audit'"
            ).fetchone()
            is None
        )


def test_preflight_cli_reports_gate_and_never_needs_signer_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "legacy.sqlite3"
    legacy_history(path)
    monkeypatch.setattr(
        "noyra.core.credentials.read_secret_file",
        Mock(return_value=canonical_json(policy_payload_for_tests())),
    )
    rpc = Mock(side_effect=AssertionError("preflight must never create RPC"))
    monkeypatch.setattr("noyra.signer_service.HTTPRPC", rpc)
    with pytest.raises(SystemExit) as result:
        __main__._signer_state_command(
            ["preflight", "--snapshot", str(path), "--policy-credential", "unused"]
        )
    assert result.value.code == 1
    assert strict_json_loads(capsys.readouterr().out)["history_blocks_transfers"]
    rpc.assert_not_called()


def test_audit_failure_rolls_back_every_reconciliation_write(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    prepare_legacy(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE signer_reconciliation_audit (request_id, review_reference, result_json)"
        )
        db.execute(
            "CREATE TRIGGER audit_failure BEFORE INSERT ON signer_reconciliation_audit "
            "BEGIN SELECT RAISE(ABORT, 'audit write failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit write failed"):
        apply(path, FinalizedRPC())
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT status,payment_id FROM signer_requests").fetchone() == (
            "unknown",
            None,
        )
        assert db.execute("SELECT COUNT(*) FROM signer_payment_authorizations").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM signer_reconciliation_audit").fetchone()[0] == 0
        db.row_factory = sqlite3.Row
        assert SignerState(db).signing_blocked()


def test_legacy_reconciliation_preserves_block_for_other_unlinked_requests(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    prepare_legacy(path)
    with closing(sqlite3.connect(path)) as db, db:
        # Simulate a second older request present at migration time.
        db.execute("DROP TRIGGER signer_requires_policy_authorization")
        db.execute(
            "INSERT INTO signer_requests (request_id,transfer_hash,status,tx_hash,chain_id,nonce,"
            "gas_limit,max_fee_per_gas) VALUES (?,?,?,?,?,?,?,?)",
            ("other", "unknown", "unknown", None, CHAIN_ID, 1, 21000, "2000000000"),
        )
    assert apply(path, FinalizedRPC())["history_blocked_after_review"]
    state = SignerState.open(path)
    try:
        assert state.signing_blocked()
    finally:
        state.close()


def test_reconcile_requires_database_owner_before_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    path = tmp_path / "legacy.sqlite3"
    prepare_legacy(path)
    monkeypatch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1, raising=False)
    with pytest.raises(SignerError, match="signer database owner"):
        apply(path, FinalizedRPC())
