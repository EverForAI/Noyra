from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from pydantic import SecretStr, ValidationError

from noyra.core.at_rest import _windows_harden
from noyra.core.types import content_hash
from noyra.http_routes.auth import _verify_trusted_proxy_principal_request_bound
from noyra.service import (
    NoyraHTTPServer,
    ServiceSettings,
    _load_public_post_hash_key,
    _verify_trusted_proxy_principal,
)


def _settings(**changes: object) -> ServiceSettings:
    values: dict[str, Any] = {
        "data_dir": Path(".runtime/test-security-profile"),
        "subject_id": "Noyra-security-profile",
        "genesis_hash": content_hash({"test": "security-profile"}),
        "admin_token": SecretStr("admin-token-with-sufficient-entropy-123456"),
    }
    if changes.get("profile") == "production":
        values["at_rest_mode"] = "required"
        values["backup_keyring_path"] = Path(".runtime/test-security-profile/backup.keys")
    values.update(changes)
    return ServiceSettings(**values)


def _resolved_client_ip(peer: str, forwarded_for: object, cidrs: tuple[str, ...]) -> str:
    owner = cast(Any, SimpleNamespace(settings=SimpleNamespace(trusted_proxy_cidrs=cidrs)))
    return NoyraHTTPServer.client_ip(owner, peer, cast(Any, forwarded_for))


@pytest.mark.parametrize("cidr", ["0.0.0.0/0", "::/0"])
def test_trusted_proxy_configuration_rejects_default_routes(cidr: str) -> None:
    with pytest.raises(ValidationError, match="default routes cannot be trusted"):
        _settings(trusted_proxy_cidrs=(cidr,))


def test_client_ip_ignores_forwarded_headers_without_trusted_peer() -> None:
    assert _resolved_client_ip("198.51.100.7", "203.0.113.99", ()) == "198.51.100.7"
    assert _resolved_client_ip("198.51.100.7", "203.0.113.99", ("127.0.0.1/32",)) == "198.51.100.7"


def test_client_ip_walks_repeated_forwarded_headers_from_proxy_side() -> None:
    assert (
        _resolved_client_ip(
            "127.0.0.1",
            ["203.0.113.99", "198.51.100.7, 127.0.0.1"],
            ("127.0.0.1/32", "::1/128"),
        )
        == "198.51.100.7"
    )


def test_client_ip_resolves_ipv6_proxy_chain() -> None:
    assert _resolved_client_ip("::1", "2001:db8::7, ::1", ("::1/128",)) == "2001:db8::7"


@pytest.mark.parametrize(
    "forwarded_for",
    [
        ["198.51.100.7", "malformed"],
        ["x" * 4_097],
        ["198.51.100.7"] * 33,
        [", ".join(["198.51.100.7"] * 33)],
    ],
)
def test_client_ip_fails_closed_on_malformed_or_over_budget_chains(
    forwarded_for: list[str],
) -> None:
    assert _resolved_client_ip("127.0.0.1", forwarded_for, ("127.0.0.1/32",)) == "127.0.0.1"


def test_production_profile_defaults_admin_session_cookie_to_secure() -> None:
    settings = _settings(profile="production")
    assert settings.profile == "production"
    assert settings.admin_session_cookie_secure is True


def test_strict_migration_review_requires_a_proxy_hmac_key() -> None:
    with pytest.raises(ValueError, match="requires a signed proxy principal HMAC key"):
        _settings(migration_require_independent_review=True)

    configured = _settings(
        migration_require_independent_review=True,
        migration_proxy_principal_hmac_key=SecretStr("p" * 32),
        trusted_proxy_cidrs=("127.0.0.1/32",),
    )
    assert configured.migration_require_independent_review is True


def test_trusted_proxy_principal_requires_fresh_request_bound_signature() -> None:
    principal = "alice@example.test"
    timestamp = "1700000000"
    method = "POST"
    path = "/api/admin/migration/proposals/id/approve"
    key = "proxy-signing-key-that-is-at-least-32-bytes"
    message = "\n".join(
        (
            "noyra-authenticated-principal/v1",
            principal,
            timestamp,
            method,
            path,
        )
    ).encode()
    signature = hmac.new(key.encode(), message, hashlib.sha256).hexdigest()

    def verify(
        candidate_principal: str = principal,
        candidate_timestamp: str = timestamp,
        candidate_peer: str = "127.0.0.1",
        candidate_method: str = method,
        candidate_path: str = path,
    ) -> str | None:
        return _verify_trusted_proxy_principal(
            candidate_principal,
            candidate_timestamp,
            signature,
            candidate_peer,
            trusted_proxy_cidrs=("127.0.0.1/32",),
            hmac_key=SecretStr(key),
            method=candidate_method,
            path=candidate_path,
            now=int(timestamp),
        )

    assert verify() == principal
    assert verify(candidate_principal="mallory@example.test") is None
    assert verify(candidate_peer="192.0.2.10") is None
    assert verify(candidate_timestamp="1699999939") is None
    assert verify(candidate_method="GET") is None
    assert verify(candidate_path=path + "?task=another") is None


def test_request_bound_proxy_principal_v2_binds_body_target_and_nonce() -> None:
    principal = "alice@example.test"
    timestamp = "1700000000"
    method = "POST"
    target = "/api/admin/migration/proposals/proposal-1/approve?source=operator"
    body = b'{"idempotency_key":"review-1"}'
    body_digest = hashlib.sha256(body).hexdigest()
    nonce = "n" * 32
    key = "proxy-signing-key-that-is-at-least-32-bytes"
    message = "\n".join(
        (
            "noyra-authenticated-principal/v2",
            principal,
            timestamp,
            method,
            target,
            body_digest,
            nonce,
        )
    ).encode("ascii")
    signature = hmac.new(key.encode(), message, hashlib.sha256).hexdigest()

    def verify(
        *,
        candidate_principal: str = principal,
        candidate_timestamp: str = timestamp,
        candidate_peer: str = "127.0.0.1",
        candidate_method: str = method,
        candidate_target: str = target,
        candidate_nonce: str = nonce,
        candidate_body_digest: str = body_digest,
        candidate_actual_body_digest: str = body_digest,
        candidate_version: str = "2",
        now: int = int(timestamp),
    ) -> Any:
        return _verify_trusted_proxy_principal_request_bound(
            candidate_principal,
            candidate_timestamp,
            signature,
            candidate_peer,
            protocol_version=candidate_version,
            nonce=candidate_nonce,
            body_sha256=candidate_body_digest,
            actual_body_sha256=candidate_actual_body_digest,
            trusted_proxy_cidrs=("127.0.0.1/32",),
            hmac_key=SecretStr(key),
            method=candidate_method,
            request_target=candidate_target,
            now=now,
        )

    assertion = verify()
    assert assertion is not None
    assert assertion.principal == principal
    assert assertion.nonce_digest == hashlib.sha256(nonce.encode("ascii")).hexdigest()
    assert assertion.request_digest == hashlib.sha256(message).hexdigest()
    assert (
        verify(
            candidate_actual_body_digest=hashlib.sha256(
                b'{"idempotency_key":"changed"}'
            ).hexdigest()
        )
        is None
    )
    assert verify(candidate_body_digest="0" * 64) is None
    assert verify(candidate_target=target + "&proposal=other") is None
    assert verify(candidate_nonce="m" * 32) is None
    assert verify(candidate_version="1") is None
    assert verify(candidate_method="GET") is None
    assert verify(candidate_peer="192.0.2.12") is None
    assert verify(now=int(timestamp) + 61) is None


def test_production_profile_rejects_insecure_non_loopback_listener() -> None:
    with pytest.raises(ValueError, match=r"production.*loopback"):
        _settings(
            profile="production",
            host="0.0.0.0",
            allow_insecure_non_loopback=True,
        )


def test_container_internal_production_profile_allows_container_listener() -> None:
    settings = _settings(
        profile="production",
        deployment_profile="container_internal",
        host="0.0.0.0",
        allow_insecure_non_loopback=True,
    )
    assert settings.deployment_profile == "container_internal"


def test_container_internal_profile_requires_explicit_insecure_opt_in() -> None:
    with pytest.raises(ValueError, match="container_internal"):
        _settings(
            profile="production",
            deployment_profile="container_internal",
            host="0.0.0.0",
        )


def test_from_env_reads_profile_and_production_cookie_default() -> None:
    environment = {
        "NOYRA_PROFILE": "production",
        "NOYRA_DATA_DIR": ".runtime/test-security-profile-env",
        "NOYRA_SUBJECT_ID": "Noyra-security-profile-env",
        "NOYRA_GENESIS_HASH": content_hash({"test": "security-profile-env"}),
        "NOYRA_ADMIN_TOKEN": "admin-token-with-sufficient-entropy-123456",
        "NOYRA_HOST": "127.0.0.1",
        "NOYRA_AT_REST_MODE": "required",
        "NOYRA_BACKUP_KEYRING_PATH": ".runtime/test-security-profile-env/backup.keys",
    }
    with patch.dict(os.environ, environment, clear=False):
        settings = ServiceSettings.from_env()
    assert settings.profile == "production"
    assert settings.admin_session_cookie_secure is True


def test_production_settings_require_at_rest_enforcement() -> None:
    with pytest.raises(ValueError, match="production profile requires at-rest protection"):
        _settings(
            profile="production",
            at_rest_mode="development",
            backup_keyring_path=None,
        )


def test_production_settings_require_integrity_monitoring() -> None:
    with pytest.raises(ValueError, match="integrity monitoring"):
        _settings(profile="production", integrity_mode="off")


def test_production_from_env_requires_explicit_genesis_hash() -> None:
    environment = {
        "NOYRA_PROFILE": "production",
        "NOYRA_DATA_DIR": ".runtime/test-security-profile-genesis",
        "NOYRA_SUBJECT_ID": "Noyra-security-profile-genesis",
        "NOYRA_ADMIN_TOKEN": "admin-token-with-sufficient-entropy-123456",
        "NOYRA_HOST": "127.0.0.1",
        "NOYRA_AT_REST_MODE": "required",
        "NOYRA_BACKUP_KEYRING_PATH": ".runtime/test-security-profile-genesis/backup.keys",
    }
    with (
        patch.dict(os.environ, environment, clear=True),
        pytest.raises(ValueError, match="explicit NOYRA_GENESIS_HASH"),
    ):
        ServiceSettings.from_env()


def test_production_from_env_defaults_runtime_export_off() -> None:
    environment = {
        "NOYRA_PROFILE": "production",
        "NOYRA_DATA_DIR": ".runtime/test-security-profile-export",
        "NOYRA_SUBJECT_ID": "Noyra-security-profile-export",
        "NOYRA_GENESIS_HASH": content_hash({"test": "export"}),
        "NOYRA_ADMIN_TOKEN": "admin-token-with-sufficient-entropy-123456",
        "NOYRA_HOST": "127.0.0.1",
        "NOYRA_AT_REST_MODE": "required",
        "NOYRA_BACKUP_KEYRING_PATH": ".runtime/test-security-profile-export/backup.keys",
    }
    with patch.dict(os.environ, environment, clear=True):
        settings = ServiceSettings.from_env()
    assert settings.developer_log_export_enabled is False


def test_operator_token_file_rejects_symlink(tmp_path: Path) -> None:
    if not hasattr(os, "symlink"):
        pytest.skip("symlink is unavailable")
    target = tmp_path / "target.token"
    target.write_text("operator-token-with-sufficient-entropy-123456", encoding="ascii")
    link = tmp_path / "operator.token"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")
    with pytest.raises(ValueError, match="operator token file"):
        ServiceSettings._read_operator_token_file(link)


def test_preflight_env_file_does_not_inherit_unlisted_noyra_variables(tmp_path: Path) -> None:
    hash_key = tmp_path / "public-hash.key"
    hash_key.write_text("stable-public-ip-hash-key-which-is-long-enough", encoding="utf-8")
    if os.name == "posix":
        hash_key.chmod(0o600)
    env_file = tmp_path / "noyra.env"
    env_file.write_text(
        "\n".join(
            [
                "NOYRA_PROFILE=production",
                "NOYRA_DATA_DIR=" + str(tmp_path / "data"),
                "NOYRA_SUBJECT_ID=Noyra-security-profile-env-file",
                "NOYRA_GENESIS_HASH=" + content_hash({"test": "env-file"}),
                "NOYRA_ADMIN_TOKEN=admin-token-with-sufficient-entropy-123456",
                "NOYRA_HOST=127.0.0.1",
                "NOYRA_PUBLIC_SITE_URL=https://admin.example",
                "NOYRA_PUBLIC_HASH_KEY_FILE=" + str(hash_key),
                "NOYRA_AT_REST_MODE=required",
                "NOYRA_BACKUP_KEYRING_PATH=" + str(tmp_path / "backup.keys"),
            ]
        ),
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": "src",
            "NOYRA_TRUSTED_PROXY_CIDRS": "192.0.2.0/24",
        }
    )
    result = subprocess.run(
        [sys.executable, "scripts/preflight-production.py", "--env-file", str(env_file)],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    payload = json.loads(result.stdout)
    assert result.returncode != 0
    assert any(
        item["id"] == "trusted_proxy_cidrs" and item["status"] == "fail"
        for item in payload["checks"]
    )


def test_production_preflight_reports_missing_trusted_proxy_cidr() -> None:
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": "src",
            "NOYRA_PROFILE": "production",
            "NOYRA_DATA_DIR": ".runtime/test-security-profile-preflight",
            "NOYRA_SUBJECT_ID": "Noyra-security-profile-preflight",
            "NOYRA_GENESIS_HASH": content_hash({"test": "security-profile-preflight"}),
            "NOYRA_ADMIN_TOKEN": "admin-token-with-sufficient-entropy-123456",
            "NOYRA_HOST": "127.0.0.1",
            "NOYRA_PUBLIC_SITE_URL": "https://admin.example",
            "NOYRA_TRUSTED_PROXY_CIDRS": "",
            "NOYRA_AT_REST_MODE": "required",
            "NOYRA_BACKUP_KEYRING_PATH": ".runtime/test-security-profile-preflight/backup.keys",
        }
    )
    result = subprocess.run(
        [sys.executable, "scripts/preflight-production.py"],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    payload = json.loads(result.stdout)
    assert result.returncode != 0
    assert any(
        item["id"] == "trusted_proxy_cidrs" and item["status"] == "fail"
        for item in payload["checks"]
    )


def test_production_preflight_rejects_missing_persistent_public_hash_key(
    tmp_path: Path,
) -> None:
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": "src",
            "NOYRA_PROFILE": "production",
            "NOYRA_DATA_DIR": str(tmp_path / "data"),
            "NOYRA_SUBJECT_ID": "Noyra-security-profile-hash-key",
            "NOYRA_GENESIS_HASH": content_hash({"test": "security-profile-hash-key"}),
            "NOYRA_ADMIN_TOKEN": "admin-token-with-sufficient-entropy-123456",
            "NOYRA_HOST": "127.0.0.1",
            "NOYRA_PUBLIC_SITE_URL": "https://admin.example",
            "NOYRA_TRUSTED_PROXY_CIDRS": "192.0.2.0/24",
            "NOYRA_PUBLIC_HASH_KEY_FILE": str(tmp_path / "missing.key"),
            "NOYRA_AT_REST_MODE": "required",
            "NOYRA_BACKUP_KEYRING_PATH": str(tmp_path / "backup.keys"),
        }
    )
    result = subprocess.run(
        [sys.executable, "scripts/preflight-production.py"],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    payload = json.loads(result.stdout)

    assert result.returncode != 0
    assert any(
        item["id"] == "public_hash_key" and item["status"] == "fail" for item in payload["checks"]
    )


def test_public_post_hash_key_is_stable_when_reloaded_after_restart(tmp_path: Path) -> None:
    key_path = tmp_path / "public-hash.key"
    key_path.write_text("stable-public-ip-hash-key-which-is-long-enough", encoding="utf-8")
    if os.name == "posix":
        key_path.chmod(0o600)
    elif os.name == "nt":
        _windows_harden(tmp_path, entire_tree=True)
    settings = _settings(profile="production", public_hash_key_file=key_path)

    first_process_key = _load_public_post_hash_key(settings)
    restarted_process_key = _load_public_post_hash_key(settings)

    assert first_process_key == restarted_process_key
    assert first_process_key is not None and len(first_process_key) >= 32


def test_production_service_rejects_missing_public_post_hash_key(tmp_path: Path) -> None:
    settings = _settings(
        profile="production",
        public_hash_key_file=tmp_path / "missing-public-hash.key",
    )

    with pytest.raises(ValueError, match="persistent public anti-abuse hash key"):
        _load_public_post_hash_key(settings)
