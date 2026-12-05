"""Exercise the approved-payment lifecycle with sandboxed systemd test units."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name != "posix" or os.environ.get("NOYRA_TEST_SYSTEMD_CREDENTIALS") != "1",
    reason="requires explicit opt-in to isolated systemd transient services",
)

_ISSUER = """
import json
import os
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_signer_order_approval import approval, signed_payload

issuer = Ed25519PrivateKey.generate()
now = int(time.time())
window = dict(not_before=now - 60, expires_at=now + 900)
print(json.dumps({
    'uid': os.geteuid(),
    'approved': signed_payload(
        issuer, [approval(**window), approval(payment_id='revoked', **window)],
    ),
    'revoked': signed_payload(issuer, [], policy_version=3),
}))
"""

_SIGNER = """
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from noyra import __main__
from noyra.signer_service import SignerHTTPServer
from test_signer_order_approval import REQUEST
from test_signer_policy_budget import NonceRPC
from test_signer_service import TOKEN, valid_transfer_payload
from test_signer_state_admin import FinalizedRPC

state = Path(sys.argv[1])
mode = sys.argv[2]
credentials = Path(os.environ['CREDENTIALS_DIRECTORY'])
assert os.geteuid() == state.stat().st_uid
assert os.geteuid() != int(sys.argv[3])
assert os.readlink('/proc/self/ns/net') != sys.argv[4]


def check_snapshot(connection):
    with tempfile.TemporaryDirectory(dir=state) as directory:
        path = Path(directory) / 'review.sqlite3'
        connection.execute('VACUUM INTO ?', (str(path),))
        previous = path.read_bytes()
        capture = io.StringIO()
        with redirect_stdout(capture):
            __main__._signer_state_command([
                'preflight', '--snapshot', str(path),
                '--policy-credential', str(credentials / 'transfer-policy'),
            ])
        report = json.loads(capture.getvalue())
        assert path.read_bytes() == previous
        assert report['independent_order_approval_required']
        assert report['policy_enabled'] and not report['history_blocks_transfers']
        assert report['request_count'] == (0 if mode == 'approved' else 1)


def transfer(server, order, attempt, nonce):
    import httpx

    return httpx.post(
        server.url + '/v2/transfer',
        json={'protocol_version': 2, 'payment_id': order,
              'request_id': f'{order}:attempt:{attempt}',
              'transfer': valid_transfer_payload(nonce=nonce)},
        headers={'Authorization': 'Bearer ' + TOKEN},
        trust_env=False,
        timeout=3.0,
    )


class TestServer(SignerHTTPServer):
    def serve_forever(self):
        check_snapshot(self.engine.state.connection)
        thread = Thread(target=super().serve_forever)
        thread.start()
        try:
            if mode == 'approved':
                response = transfer(self, 'unapproved', 1, 0)
                assert response.status_code == 400
                assert response.json()['code'] == 'order_approval_denied'
                assert rpc.calls == []
                response = transfer(self, 'order', 1, 0)
                assert response.status_code == 409
                assert response.json()['code'] == 'broadcast_unknown'
                assert rpc.sent_raw_transactions == [response.json()['tx_hash']]
            else:
                response = transfer(self, 'revoked', 1, 1)
                assert response.status_code == 400
                assert response.json()['code'] == 'order_approval_denied'
                assert rpc.calls == []
                saved = self.engine.state.connection.execute(
                    'SELECT tx_hash FROM signer_requests WHERE request_id=?', (REQUEST,),
                ).fetchone()
                response = transfer(self, 'order', 2, 0)
                assert response.status_code == 409
                assert response.json()['code'] == 'broadcast_unknown'
                assert response.json()['tx_hash'] == saved['tx_hash']
                assert rpc.sent_raw_transactions == []
        finally:
            self.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


if mode == 'reconcile':
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(state / 'signer.sqlite3')) as connection:
        tx_hash = connection.execute(
            'SELECT tx_hash FROM signer_requests WHERE request_id=?', (REQUEST,),
        ).fetchone()[0]
        authorized_at = connection.execute(
            'SELECT authorized_at FROM signer_payment_authorizations WHERE request_id=?',
            (REQUEST,),
        ).fetchone()[0]
    rpc = FinalizedRPC(tx_hash)
    arguments = [
        'reconcile', '--state', str(state / 'signer.sqlite3'),
        '--request-id', REQUEST, '--tx-hash', tx_hash, '--review-reference', 'systemd-test',
        '--rpc-url-credential', str(credentials / 'sepolia-rpc-url'),
        '--policy-credential', str(credentials / 'transfer-policy'),
    ]
    with patch('noyra.signer_service.HTTPRPC', return_value=rpc, create=False), patch.object(
        rpc, 'close', create=True,
    ):
        first = io.StringIO()
        with redirect_stdout(first):
            __main__._signer_state_command(arguments)
        second = io.StringIO()
        with redirect_stdout(second):
            __main__._signer_state_command(arguments)
        assert json.loads(first.getvalue()) == json.loads(second.getvalue())
        assert json.loads(first.getvalue())['chain_status'] == 1
    with closing(sqlite3.connect(state / 'signer.sqlite3')) as connection:
        assert connection.execute(
            'SELECT status, authorized_at FROM signer_payment_authorizations'
        ).fetchall() == [('broadcast', authorized_at)]
        assert connection.execute(
            'SELECT review_reference FROM signer_reconciliation_audit'
        ).fetchall() == [('systemd-test',)]
else:
    rpc = NonceRPC(nonce=0 if mode == 'approved' else 1)
    if mode == 'approved':
        rpc.raise_after_send = TimeoutError()
    with patch('noyra.signer_service.HTTPRPC', return_value=rpc), patch.object(
        rpc, 'close', create=True,
    ), patch('noyra.signer_service.SignerHTTPServer', TestServer):
        __main__._signer_command([
            '--state', str(state / 'signer.sqlite3'), '--keystore', str(state / 'wallet.json'),
            '--wallet-password-credential', str(credentials / 'wallet-password'),
            '--rpc-url-credential', str(credentials / 'sepolia-rpc-url'),
            '--bearer-token-credential', str(credentials / 'signer-token'),
            '--policy-credential', str(credentials / 'transfer-policy'), '--port', '0',
        ])
print(json.dumps({'phase': mode, 'signer_uid': os.geteuid()}))
"""


def test_order_approval_lifecycle_in_isolated_systemd_services() -> None:
    if sys.platform == "win32":
        pytest.skip("requires a POSIX systemd test host")
    if os.geteuid() != 0 or Path("/proc/1/comm").read_text().strip() != "systemd":
        pytest.skip("requires a root-run systemd test host")
    import pwd

    from noyra.core.types import canonical_json
    from noyra.wallet.keystore import create_keystore
    from test_signer_service import TOKEN

    repo = Path(__file__).resolve().parents[1]
    issuer = pwd.getpwnam("daemon")
    signer = pwd.getpwnam("nobody")
    assert issuer.pw_uid != signer.pw_uid
    with tempfile.TemporaryDirectory(prefix="noyra-approval-test-", dir="/run") as directory:
        root = Path(directory)
        root.chmod(0o755)

        def run_service(
            label: str,
            user: str,
            group_id: int,
            script: str,
            *args: str,
            extra: tuple[str, ...] = (),
        ) -> str:
            unit = f"{root.name}-{label}.service"
            entrypoint = root / f"{label}.py"
            entrypoint.write_text(script, encoding="utf-8")
            try:
                result = subprocess.run(
                    [
                        "systemd-run",
                        "--quiet",
                        "--wait",
                        "--pipe",
                        "--collect",
                        f"--unit={unit}",
                        "-p",
                        f"User={user}",
                        "-p",
                        f"Group={group_id}",
                        "-p",
                        "PrivateNetwork=yes",
                        "-p",
                        "ProtectSystem=strict",
                        "-p",
                        "NoNewPrivileges=yes",
                        "-p",
                        "UMask=0077",
                        "-p",
                        "TimeoutStartSec=45s",
                        "-p",
                        "RuntimeMaxSec=45s",
                        "-p",
                        f"Environment=PYTHONPATH={repo / 'src'}:{repo / 'tests'}",
                        "-p",
                        "Environment=PYTHONDONTWRITEBYTECODE=1",
                        *extra,
                        sys.executable,
                        str(entrypoint),
                        *args,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=55,
                    check=False,
                )
                assert result.returncode == 0, result.stderr
                return result.stdout
            finally:
                subprocess.run(
                    ["systemctl", "stop", unit],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )

        policies = json.loads(run_service("issuer", issuer.pw_name, issuer.pw_gid, _ISSUER))
        assert policies["uid"] == issuer.pw_uid
        state = root / "state"
        state.mkdir(mode=0o700)
        inputs = root / "inputs"
        inputs.mkdir(mode=0o700)
        password = "synthetic " + secrets.token_hex(16)
        create_keystore(state / "wallet.json", password, private_key="0x" + "11" * 32)
        for file in (state, state / "wallet.json"):
            os.chown(file, signer.pw_uid, signer.pw_gid)

        def credential(name: str, value: str) -> tuple[str, str]:
            path = inputs / name
            path.write_text(value + "\n", encoding="utf-8")
            path.chmod(0o600)
            return "-p", f"LoadCredential={name}:{path}"

        common = (
            "-p",
            f"ReadWritePaths={state}",
            *credential("wallet-password", password),
            *credential("sepolia-rpc-url", "https://rpc.example/synthetic"),
            *credential("signer-token", TOKEN),
        )
        for phase, policy in (
            ("approved", "approved"),
            ("revoked", "revoked"),
            ("reconcile", "revoked"),
        ):
            result = run_service(
                phase,
                signer.pw_name,
                signer.pw_gid,
                _SIGNER,
                str(state),
                phase,
                str(issuer.pw_uid),
                os.readlink("/proc/1/ns/net"),
                extra=common + credential("transfer-policy", canonical_json(policies[policy])),
            )
            assert json.loads(result) == {"phase": phase, "signer_uid": signer.pw_uid}
            assert not (Path("/run/credentials") / f"{root.name}-{phase}.service").exists()
