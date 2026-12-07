import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import NoReturn

from noyra import __version__


def _setup_command(arguments: list[str]) -> None:
    """Run deployment setup while keeping failures machine-readable."""
    from noyra.deployment_setup import SetupError, SetupOptions, SetupRunner

    parser = argparse.ArgumentParser(prog="noyra setup")
    parser.add_argument("--mode", choices=("local", "public", "cloudflare"), default="local")
    parser.add_argument("--public-domain")
    parser.add_argument("--admin-domain")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument(
        "--env-file", dest="env_path", type=Path, default=Path("/etc/noyra/noyra.env")
    )
    parser.add_argument(
        "--caddyfile", dest="caddy_path", type=Path, default=Path("/etc/caddy/Caddyfile")
    )
    parser.add_argument(
        "--backup-root",
        type=Path,
        default=Path(os.getenv("NOYRA_BACKUP_ROOT", "/var/backups/noyra")),
    )
    parser.add_argument("--tunnel-token-file", type=Path)
    parser.add_argument("--server", default=os.getenv("NOYRA_SERVER", "server"))
    options = parser.parse_args(arguments)
    try:
        prompted_tunnel_token = None
        if (
            options.mode in ("public", "cloudflare")
            and options.non_interactive
            and (not options.public_domain or not options.admin_domain)
        ):
            raise SetupError(
                "DOMAINS_REQUIRED",
                "--public-domain and --admin-domain are required in non-interactive mode",
            )
        if (
            options.mode == "cloudflare"
            and options.tunnel_token_file is None
            and not options.non_interactive
        ):
            prompted_tunnel_token = getpass.getpass("Cloudflare tunnel token: ")
        setup_options = SetupOptions(
            mode=options.mode,
            public_domain=options.public_domain,
            admin_domain=options.admin_domain,
            env_path=options.env_path,
            caddy_path=options.caddy_path,
            tunnel_token_path=options.tunnel_token_file,
            tunnel_token=prompted_tunnel_token,
            dry_run=options.dry_run,
            non_interactive=options.non_interactive,
            replace=options.replace,
            backup_root=options.backup_root,
            server=options.server,
        )
        result = SetupRunner(setup_options).run()
    except SetupError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
    if not result.ok:
        print(result.stderr or "NOYRA_SETUP_FAILED: setup failed", file=sys.stderr)
        raise SystemExit(2)
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    elif result.actions:
        print("\n".join(result.actions))


def _backup_key_command(arguments: list[str]) -> None:
    from noyra.backup_key_cli import run

    run(arguments)


def _backup_command(arguments: list[str], *, restore: bool) -> None:
    from noyra.core.at_rest import AtRestConfig, AtRestGuard, EncryptedBackupManager

    parser = argparse.ArgumentParser(
        prog="python -m noyra restore-backup" if restore else "python -m noyra backup"
    )
    if restore:
        parser.add_argument("--input", required=True, type=Path)
        parser.add_argument(
            "--target",
            type=Path,
            default=Path(os.getenv("NOYRA_DATA_DIR", ".runtime/data")),
        )
        options = parser.parse_args(arguments)
        data_root = options.target
    else:
        parser.add_argument("--output", required=True, type=Path)
        options = parser.parse_args(arguments)
        data_root = Path(os.getenv("NOYRA_DATA_DIR", ".runtime/data"))
    config = AtRestConfig.from_env(data_root)
    if config.backup_keyring_path is None:
        parser.error("NOYRA_BACKUP_KEYRING_PATH is required")
    guard = AtRestGuard(config)
    guard.prepare()
    guard.require_ready()
    manager = EncryptedBackupManager(data_root, config.backup_keyring_path)
    if restore:
        restored = manager.restore(options.input, data_root)
        guard.post_initialize()
        guard.require_ready()
        print(json.dumps({"restored": str(restored)}, sort_keys=True))
    else:
        artifact = manager.create(options.output)
        print(json.dumps(artifact.public(), sort_keys=True))


def _storage_check_command(arguments: list[str]) -> None:
    """Validate the native data path without creating or modifying state."""
    from noyra.core.storage_mode import StorageMode, detect_storage_layout

    parser = argparse.ArgumentParser(prog="python -m noyra storage-check")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.getenv("NOYRA_DATA_DIR", "/var/lib/noyra")),
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=Path(os.getenv("NOYRA_BACKUP_ROOT", "/var/backups/noyra")),
    )
    parser.add_argument(
        "--require-backup",
        action="store_true",
        help="return an unavailable exit status unless the configured backup path is ready",
    )
    options = parser.parse_args(arguments)
    layout = detect_storage_layout(options.data_dir, options.backup_dir)
    from noyra.core.storage_mode import resolve_storage_profile

    try:
        storage_profile = resolve_storage_profile(
            os.getenv("NOYRA_PROFILE", "development"), os.getenv("NOYRA_STORAGE_PROFILE")
        )
    except ValueError as error:
        raise SystemExit(78) from error
    require_backup = options.require_backup or storage_profile == "recovery_capable"
    payload = layout.public()
    payload.update(
        {
            "storage_profile": storage_profile,
            "backup_required": require_backup,
        }
    )
    print(json.dumps(payload, sort_keys=True))
    if (
        layout.mode is StorageMode.UNAVAILABLE
        or not layout.writable
        or (require_backup and not layout.backup_ready)
    ):
        raise SystemExit(78)


class _WalletArgumentParser(argparse.ArgumentParser):
    """Argument parser that never echoes untrusted argument values."""

    def error(self, message: str) -> NoReturn:  # pragma: no cover - exercised through subprocess
        del message
        self.exit(2, "wallet setup arguments are invalid\n")


def _wallet_setup_command(arguments: list[str]) -> None:
    """Create or import an encrypted local wallet from hidden prompts."""
    from noyra.wallet.keystore import create_keystore, read_password_file

    parser = _WalletArgumentParser(prog="python -m noyra wallet-setup", add_help=True)
    parser.add_argument("action", nargs="?", choices=("init", "import"), default="init")
    parser.add_argument("--path", "--keystore", dest="path", required=True, type=Path)
    parser.add_argument("--password-file", type=Path)
    try:
        options = parser.parse_args(arguments)
        if options.password_file is None:
            password = getpass.getpass("Wallet password: ")
        else:
            password = read_password_file(options.password_file)
        private_key: str | None = None
        if options.action == "import":
            private_key = getpass.getpass("Private key (hidden): ")
        address = create_keystore(options.path, password, private_key=private_key)
    except SystemExit:
        raise
    except Exception as exc:
        # Never expose paths, dependency errors, passwords, or key material.
        del exc
        print("wallet setup failed", file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps({"address": address}, sort_keys=True))


def _wallet_command(arguments: list[str]) -> None:
    """Compatibility wrapper for ``wallet init|import --keystore PATH``."""
    parser = _WalletArgumentParser(prog="python -m noyra wallet")
    parser.add_argument("action", choices=("init", "import"))
    parser.add_argument("--keystore", required=True, type=Path)
    parser.add_argument("--password-file", type=Path)
    options = parser.parse_args(arguments)
    forwarded = [options.action, "--path", str(options.keystore)]
    if options.password_file is not None:
        forwarded.extend(("--password-file", str(options.password_file)))
    _wallet_setup_command(forwarded)


def _signer_command(arguments: list[str]) -> None:
    from noyra.core.credentials import read_secret_file
    from noyra.signer_policy import CHAIN_ID, MAX_POLICY_CREDENTIAL_BYTES, SignerPolicy
    from noyra.signer_service import HTTPRPC, SignerEngine, SignerHTTPServer, SignerState
    from noyra.wallet.keystore import load_account, read_password_credential
    from noyra.wallet.types import canonical_evm_address

    parser = argparse.ArgumentParser(prog="python -m noyra signer")
    parser.add_argument("--keystore", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--wallet-password-credential", type=Path, required=True)
    parser.add_argument("--rpc-url-credential", type=Path, required=True)
    parser.add_argument("--bearer-token-credential", type=Path, required=True)
    parser.add_argument("--policy-credential", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--chain-id", type=int, default=CHAIN_ID)
    options = parser.parse_args(arguments)
    if options.host != "127.0.0.1" or options.chain_id != CHAIN_ID:
        raise SystemExit("signer configuration is invalid")
    password = read_password_credential(options.wallet_password_credential)
    token = read_secret_file(options.bearer_token_credential, label="signer bearer credential")
    rpc_url = read_secret_file(options.rpc_url_credential, label="signer RPC credential")
    signer_id = "staging-signer-01"
    try:
        policy = SignerPolicy.from_json(
            read_secret_file(
                options.policy_credential,
                label="signer policy credential",
                max_bytes=MAX_POLICY_CREDENTIAL_BYTES,
            ),
            expected_signer_id=signer_id,
        )
    except ValueError:
        raise SystemExit("signer policy configuration is invalid") from None
    account = load_account(options.keystore, password)
    if policy.source_address != canonical_evm_address(account.address):
        raise SystemExit("signer policy does not match wallet")
    rpc = HTTPRPC(rpc_url, options.chain_id)
    try:
        state = SignerState.open(options.state)
        try:
            engine = SignerEngine(
                account=account,
                signer_id=signer_id,
                chain_id=options.chain_id,
                rpc=rpc,
                state=state,
                policy=policy,
            )
            server = SignerHTTPServer(
                engine, bearer_token=token, host=options.host, port=options.port
            )
            try:
                server.serve_forever()
            finally:
                server.server_close()
        finally:
            state.close()
    finally:
        rpc.close()


def _signer_state_command(arguments: list[str]) -> None:
    import sqlite3

    from noyra.core.credentials import read_secret_file
    from noyra.core.deadline import operation_deadline
    from noyra.signer_policy import MAX_POLICY_CREDENTIAL_BYTES, SignerPolicy
    from noyra.signer_service import HTTPRPC, SignerError
    from noyra.signer_state_admin import preflight, reconcile

    parser = argparse.ArgumentParser(prog="python -m noyra signer-state")
    commands = parser.add_subparsers(dest="action", required=True)
    inspect = commands.add_parser("preflight", help="inspect a standalone signer database snapshot")
    inspect.add_argument("--snapshot", type=Path, required=True)
    apply = commands.add_parser("reconcile", help="record finalized inclusion for a stored request")
    apply.add_argument("--state", type=Path, required=True)
    apply.add_argument("--request-id", required=True)
    apply.add_argument("--tx-hash", required=True)
    apply.add_argument("--review-reference", required=True)
    apply.add_argument("--rpc-url-credential", type=Path, required=True)
    for command in (inspect, apply):
        command.add_argument("--policy-credential", type=Path, required=True)
    options = parser.parse_args(arguments)
    try:
        policy = SignerPolicy.from_json(
            read_secret_file(
                options.policy_credential,
                label="signer policy credential",
                max_bytes=MAX_POLICY_CREDENTIAL_BYTES,
            ),
            expected_signer_id="staging-signer-01",
        )
        result: dict[str, object]
        if options.action == "preflight":
            result = dict(preflight(options.snapshot, policy))
        else:
            rpc = HTTPRPC(
                read_secret_file(options.rpc_url_credential, label="signer RPC credential"),
                policy.chain_id,
            )
            try:
                with operation_deadline(30.0):
                    result = reconcile(
                        options.state,
                        policy,
                        rpc,
                        request_id=options.request_id,
                        tx_hash=options.tx_hash,
                        review_reference=options.review_reference,
                    )
            finally:
                rpc.close()
    except SignerError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, sqlite3.Error, ValueError, TypeError, TimeoutError):
        print("signer state operation failed", file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps(result, sort_keys=True))
    if options.action == "preflight" and result["history_blocks_transfers"]:
        raise SystemExit(1)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        _setup_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        del sys.argv[1]
        from noyra.service import main as service_main

        service_main()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "backup-key":
        _backup_key_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "backup":
        _backup_command(sys.argv[2:], restore=False)
        return
    if len(sys.argv) > 1 and sys.argv[1] == "restore-backup":
        _backup_command(sys.argv[2:], restore=True)
        return
    if len(sys.argv) > 1 and sys.argv[1] == "storage-check":
        _storage_check_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "wallet-setup":
        _wallet_setup_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "wallet":
        _wallet_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "signer-state":
        _signer_state_command(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "signer":
        _signer_command(sys.argv[2:])
        return
    print(f"Noyra {__version__} - artificial subject runtime")


if __name__ == "__main__":
    main()
