from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from pydantic import SecretStr, ValidationError

from noyra.capability import CapabilityIntegrity
from noyra.core import EventStore, SubjectKernel
from noyra.core.types import content_hash
from noyra.core.upgrade import UpgradeError
from noyra.service import NoyraHTTPServer, ServiceSettings
from test_authentication_input_contract import TOKENS, call
from test_authentication_input_contract import server as server

CAPABILITY_APPROVER_TOKEN = "synthetic-capability-approver-" + "c" * 40
UPGRADE_APPROVER_TOKEN = "synthetic-upgrade-approver-" + "u" * 40
CAPABILITY_APPROVER_BEARER = {"Authorization": f"Bearer {CAPABILITY_APPROVER_TOKEN}"}
UPGRADE_APPROVER_BEARER = {"Authorization": f"Bearer {UPGRADE_APPROVER_TOKEN}"}


def authorization(role: str) -> dict[str, str]:
    if role == "anonymous":
        return {}
    return {
        "Authorization": "Bearer " + TOKENS.get(role, "synthetic-unconfigured-token-" + "z" * 40)
    }


@pytest.mark.parametrize("role", [*TOKENS, "anonymous", "unknown"])
def test_bearer_capabilities_distinguish_reads_operator_and_export_routes(
    server: NoyraHTTPServer, role: str
) -> None:
    headers = authorization(role)
    conversation = server.conversations.create(server.kernel.subject_id, "M07 private conversation")
    classes = (
        (
            set(TOKENS),
            [
                "state/details",
                "admin/conversations",
                f"admin/conversations/{conversation['conversation_id']}/messages",
                "admin/lifecycle-summary",
                "admin/usage",
                "deliveries",
            ],
        ),
        (
            {"operator", "admin", "break_glass"},
            [
                "config/training-policy",
                "config/transports",
                "config/transports/outreach",
                "admin/migration/policy",
            ],
        ),
        ({"export", "admin", "break_glass"}, ["admin/export-jobs"]),
    )
    for prefix in ("/api/", "/api/v1/"):
        for permitted, routes in classes:
            for route in routes:
                status, body, _cookie = call(server, prefix + route, headers=headers)
                assert status == (200 if role in permitted else 401), (role, prefix, route, body)
        for suffix in ("", "/download"):
            status, body, _cookie = call(
                server, prefix + "admin/export-jobs/missing" + suffix, headers=headers
            )
            assert status == (404 if role in {"export", "admin", "break_glass"} else 401)
        assert call(server, prefix + "state", headers=headers)[0] == 200


@pytest.mark.parametrize("role", [*TOKENS, "anonymous", "unknown"])
def test_read_and_export_tokens_cannot_write_operator_conversations(
    server: NoyraHTTPServer, role: str
) -> None:
    subject = server.kernel.subject_id
    before = server.conversations.list(subject)["items"]
    allowed = role in {"operator", "admin", "break_glass"}
    for prefix in ("/api/", "/api/v1/"):
        with patch.object(
            server.conversations, "create", wraps=server.conversations.create
        ) as create:
            status, body, _cookie = call(
                server,
                prefix + "admin/conversations",
                payload={"title": f"M07 {role} write"},
                headers=authorization(role),
            )
            assert status == (200 if allowed else 401), body
            assert create.call_count == int(allowed)
    after = server.conversations.list(subject)["items"]
    assert len(after) == len(before) + (2 if allowed else 0)


def test_operator_outreach_authorization_requires_opt_in_and_rejects_stale_updates(
    server: NoyraHTTPServer,
) -> None:
    from noyra.interaction import TransportInput

    record = server.transports.configure(
        server.kernel.subject_id,
        TransportInput(channel="email", label="Synthetic mail", endpoint="smtps://mail.example"),
        actor="operator",
    )
    path = f"/api/config/transports/{record.transport_id}/outreach"
    operator = authorization("operator")
    payload: dict[str, Any] = {
        "operation": "authorize",
        "recipient": "test@EXAMPLE.COM",
        "reason": "opt-in",
        "operator_name": "Synthetic operator",
        "opt_out_email": "stop@example.com",
    }
    assert call(server, path, payload=payload, headers=operator)[0] == 400
    payload["confirm_opt_in"] = True
    for role in ("read", "export", "anonymous"):
        assert call(server, path, payload=payload, headers=authorization(role))[0] == 401
    status, entry, _ = call(server, path, payload=payload, headers=operator)
    assert status == 200 and entry["active"] is True
    status, inventory, _ = call(server, "/api/config/transports/outreach", headers=operator)
    assert status == 200 and isinstance(inventory, list)
    assert inventory[0]["eligible_recipients"] == 1
    assert "@" not in json.dumps(inventory)
    status, entry, _ = call(
        server,
        path,
        headers=operator,
        payload={"operation": "revoke", "recipient": "test@example.com", "reason": "opt-out"},
    )
    assert status == 200 and entry["active"] is False
    assert call(server, path, payload=payload, headers=operator)[0] == 409


@pytest.mark.parametrize("role", list(TOKENS))
def test_export_role_does_not_override_runtime_or_training_release_controls(
    server: NoyraHTTPServer, role: str
) -> None:
    server.settings = server.settings.model_copy(update={"developer_log_export_enabled": False})
    policy = server.training.policy(server.kernel.subject_id)
    status, _policy, _cookie = call(
        server,
        "/api/v1/config/training-policy",
        payload={"expected_version": policy.policy_version, "export_enabled": False},
        headers=authorization("admin"),
    )
    assert status == 200
    assert not server.training.policy(server.kernel.subject_id).export_enabled
    allowed = role in {"export", "admin", "break_glass"}
    with patch.object(server.export_jobs, "create", wraps=server.export_jobs.create) as create:
        for prefix in ("/api/", "/api/v1/"):
            for kind, denial in (("runtime", 404), ("training", 403)):
                for path, payload in (
                    (prefix + "admin/export-jobs", {"kind": kind}),
                    (prefix + f"admin/{kind}-export", None),
                ):
                    status, body, _cookie = call(
                        server, path, payload=payload, headers=authorization(role)
                    )
                    assert status == (denial if allowed else 401), (role, path, body)
        create.assert_not_called()
    # Disabling artifact creation does not revoke the token's existing read capability.
    assert call(server, "/api/v1/state/details", headers=authorization(role))[0] == 200


@pytest.mark.parametrize("role", ["operator", "admin"])
def test_browser_sessions_keep_read_and_csrf_writes_without_bearer_export_rights(
    server: NoyraHTTPServer, role: str
) -> None:
    status, session, cookie = call(server, "/admin/session", payload={"token": TOKENS[role]})
    assert status == 200
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    headers = {"Cookie": cookie.split(";", 1)[0]}
    assert call(server, "/api/v1/state/details", headers=headers)[0] == 200
    assert call(server, "/api/v1/config/training-policy", headers=headers)[0] == 200
    payload = {"title": "M07 session write"}
    with patch.object(server.conversations, "create", wraps=server.conversations.create) as create:
        assert call(server, "/api/admin/conversations", headers=headers, payload=payload)[0] == 401
        create.assert_not_called()
        headers["X-CSRF-Token"] = session["csrf_token"]
        assert call(server, "/api/admin/conversations", headers=headers, payload=payload)[0] == 200
    with patch.object(server.export_jobs, "create", wraps=server.export_jobs.create) as create:
        for path, export_payload in (
            ("/api/v1/admin/export-jobs", None),
            ("/api/v1/admin/export-jobs", {"kind": "runtime"}),
            ("/api/admin/runtime-export", None),
        ):
            assert call(server, path, headers=headers, payload=export_payload)[0] == 401
        create.assert_not_called()


def test_break_glass_stays_bearer_only_and_records_rejected_session(
    server: NoyraHTTPServer,
) -> None:
    with patch.object(server, "create_admin_session", wraps=server.create_admin_session) as create:
        assert call(server, "/admin/session", payload={"token": TOKENS["break_glass"]}) == (
            403,
            {"error": "break_glass_session_forbidden"},
            "",
        )
        create.assert_not_called()
    with server.kernel.database.read_transaction() as connection:
        audit = connection.execute(
            "SELECT actor,payload_json FROM audit_records "
            "WHERE action='admin_break_glass_rejected_session'"
        ).fetchall()
        assert len(audit) == 1
        assert audit[0]["actor"] == "web-break_glass"
        assert json.loads(audit[0]["payload_json"]) == {}


def test_real_private_runtime_artifact_requires_export_capability_for_download(
    server: NoyraHTTPServer,
) -> None:
    private = "M07-private-event-export-sentinel"
    EventStore(server.kernel.database).append(
        server.kernel.subject_id, "m07_test", "test", {"message": private}, privacy_level="private"
    )
    status, created, _cookie = call(
        server,
        "/api/v1/admin/export-jobs",
        payload={"kind": "runtime"},
        headers=authorization("export"),
    )
    assert status == 202, created
    job_id = created["job_id"]
    server.export_jobs.futures[job_id].result(timeout=60)
    job = server.export_jobs.get(job_id, subject_id=server.kernel.subject_id)
    assert job.status == "completed"
    artifact: bytes | None = None
    for role in [*TOKENS, "anonymous", "unknown"]:
        request = Request(
            f"http://127.0.0.1:{server.address[1]}/api/v1/admin/export-jobs/{job_id}/download",
            headers=authorization(role),
        )
        response: Any
        try:
            response = urlopen(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            body = response.read()
            if role not in {"export", "admin", "break_glass"}:
                assert response.status == 401 and json.loads(body) == {"error": "unauthorized"}
                continue
            assert response.status == 200
            assert response.headers["Content-Type"] == "application/zip"
            assert response.headers["X-Archive-SHA256"] == job.sha256
            assert hashlib.sha256(body).hexdigest() == job.sha256
            if artifact is None:
                artifact = body
            assert body == artifact
    assert artifact is not None
    with zipfile.ZipFile(BytesIO(artifact)) as archive:
        exported = b"\n".join(archive.read(name) for name in archive.namelist())
    assert private.encode() in exported
    assert all(token.encode() not in exported for token in TOKENS.values())


@pytest.fixture
def separate_approval_server(tmp_path: Path) -> Iterator[NoyraHTTPServer]:
    settings = ServiceSettings(
        data_dir=tmp_path,
        subject_id="capability-role-contract",
        genesis_hash=content_hash("capability-role-contract"),
        port=0,
        admin_token=SecretStr(TOKENS["admin"]),
        operator_token=SecretStr(TOKENS["operator"]),
        read_token=SecretStr(TOKENS["read"]),
        export_token=SecretStr(TOKENS["export"]),
        break_glass_token=SecretStr(TOKENS["break_glass"]),
        capability_grants_require_separate_token=True,
        capability_approver_token=SecretStr(CAPABILITY_APPROVER_TOKEN),
        upgrade_start_require_separate_token=True,
        upgrade_approver_token=SecretStr(UPGRADE_APPROVER_TOKEN),
    )
    kernel = SubjectKernel(tmp_path / "noyra.sqlite3", settings.subject_id, settings.genesis_hash)
    kernel.boot()
    kernel.orient()
    kernel.activate()
    http = NoyraHTTPServer(kernel, settings)
    http.start()
    try:
        yield http
    finally:
        http.close()
        kernel.close()


def test_upgrade_start_separation_preserves_reads_and_audits_the_authorized_role(
    separate_approval_server: NoyraHTTPServer,
) -> None:
    server = separate_approval_server
    manager = server.upgrade_manager
    started = {
        "task_id": "a" * 32,
        "status": "queued",
        "phase": "queued",
        "target_sha": "a" * 40,
    }
    payload = {
        "reason": "reviewed maintenance release",
        "idempotency_key": "upgrade-role-test-0001",
        "target_sha": "a" * 40,
    }
    start_paths = ("/api/admin/upgrade", "/api/v1/admin/upgrade")
    with (
        patch.object(manager, "check_version", return_value={"latest": {"sha": "a" * 40}}),
        patch.object(manager, "status", return_value={"status": "idle"}),
        patch.object(manager, "start", return_value=started) as start,
    ):
        for read_path in ("/api/v1/admin/upgrade/check", "/api/admin/upgrade/status"):
            read_status, read_body, _ = call(server, read_path, headers=authorization("operator"))
            assert read_status == 200, (read_path, read_body)
            assert (
                call(
                    server,
                    read_path,
                    headers=UPGRADE_APPROVER_BEARER,
                )[0]
                == 401
            )
        assert (
            call(
                server,
                "/api/v1/admin/usage",
                headers=UPGRADE_APPROVER_BEARER,
            )[0]
            == 401
        )
        for path in start_paths:
            for role in ("operator", "admin", "break_glass"):
                status, body, _ = call(server, path, payload=payload, headers=authorization(role))
                assert (status, body) == (403, {"error": "upgrade_approver_required"})
            assert call(server, path, payload=payload)[0] == 401
            for role in ("read", "export", "unknown"):
                status, body, _ = call(server, path, payload=payload, headers=authorization(role))
                assert (status, body) == (401, {"error": "unauthorized"})
        status, login, cookie = call(
            server, "/admin/session", payload={"token": TOKENS["operator"]}
        )
        assert status == 200
        session_headers = {
            "Cookie": cookie.split(";", 1)[0],
            "X-CSRF-Token": login["csrf_token"],
        }
        assert call(server, start_paths[0], payload=payload, headers=session_headers)[0] == 403
        assert call(server, "/admin/session", payload={"token": UPGRADE_APPROVER_TOKEN})[0] == 401
        assert (
            call(server, start_paths[0], payload=payload, headers=CAPABILITY_APPROVER_BEARER)[0]
            == 401
        )
        start.assert_not_called()
        for path in start_paths:
            status, body, _ = call(
                server,
                path,
                payload=payload,
                headers=UPGRADE_APPROVER_BEARER,
            )
            assert status == 202 and body == started
        assert start.call_count == 2
        assert start.call_args_list[0].kwargs == {
            "target_sha": "a" * 40,
            "reason": "reviewed maintenance release",
            "idempotency_key": "upgrade-role-test-0001",
        }
    with patch.object(manager, "start", side_effect=UpgradeError("upgrade_in_progress")):
        status, body, _ = call(
            server, start_paths[1], payload=payload, headers=UPGRADE_APPROVER_BEARER
        )
        assert status == 409 and body["error"] == "upgrade_in_progress"
    with server.kernel.database.read_transaction() as connection:
        events = [
            (row["action"], row["actor"])
            for row in connection.execute(
                "SELECT action, actor FROM audit_records WHERE subject_id=? "
                "AND action IN ('admin_upgrade_started', 'admin_upgrade_rejected') ORDER BY rowid",
                (server.kernel.subject_id,),
            )
        ]
    assert events == [
        ("admin_upgrade_started", "web-upgrade-approver"),
        ("admin_upgrade_started", "web-upgrade-approver"),
        ("admin_upgrade_rejected", "web-upgrade-approver"),
    ]


@pytest.mark.parametrize(
    ("capability_type", "scope", "side_effect"),
    [
        ("web_read", {"public_https": True}, False),
        ("filesystem_read", {"root": "@ROOT@"}, False),
        ("filesystem_write", {"root": "@ROOT@"}, True),
        ("publish", {"exact": ["instance:capability-role-contract"]}, True),
        ("message", {"exact": ["human:recipient@example.test"]}, True),
        ("wallet", {"exact": ["network:test-chain"]}, True),
    ],
)
def test_every_capability_grant_requires_the_dedicated_role_and_keeps_revoke_available(
    separate_approval_server: NoyraHTTPServer,
    tmp_path: Path,
    capability_type: str,
    scope: dict[str, Any],
    side_effect: bool,
) -> None:
    server = separate_approval_server
    for key, value in tuple(scope.items()):
        if value == "@ROOT@":
            scope[key] = str(tmp_path)
    payload = {
        "capability_type": capability_type,
        "scope": scope,
        "issuer": "forged-human-admin",
        "rate_limit_per_hour": 5,
        "side_effect": side_effect,
    }
    paths = ["/api/config/capabilities", "/api/v1/config/capabilities"]
    for path in paths:
        for role in ("operator", "admin", "break_glass"):
            status, body, _ = call(server, path, payload=payload, headers=authorization(role))
            assert (status, body) == (403, {"error": "capability_approver_required"})
        assert call(server, path, payload=payload)[0] == 401
        for role in ("read", "export", "unknown"):
            status, body, _ = call(server, path, payload=payload, headers=authorization(role))
            assert (status, body) == (401, {"error": "unauthorized"})
    status, login, cookie = call(server, "/admin/session", payload={"token": TOKENS["operator"]})
    assert status == 200
    session_headers = {
        "Cookie": cookie.split(";", 1)[0],
        "X-CSRF-Token": login["csrf_token"],
    }
    assert call(server, paths[0], payload=payload, headers=session_headers)[0] == 403
    assert call(server, "/admin/session", payload={"token": CAPABILITY_APPROVER_TOKEN})[:2] == (
        401,
        {"error": "unauthorized"},
    )
    for path in paths:
        status, body, _ = call(server, path, headers=CAPABILITY_APPROVER_BEARER)
        assert status == 401 and body == {"error": "unauthorized"}
    assert (
        call(
            server,
            "/api/v1/config/capabilities/unknown-grant/revoke",
            payload={"reason": "not an operator"},
            headers=CAPABILITY_APPROVER_BEARER,
        )[0]
        == 401
    )
    assert call(server, paths[0], payload=payload, headers=UPGRADE_APPROVER_BEARER)[0] == 401
    assert server.capabilities.list(server.kernel.subject_id) == []

    grants: list[dict[str, Any]] = []
    for path in paths:
        status, grant, _ = call(server, path, payload=payload, headers=CAPABILITY_APPROVER_BEARER)
        assert status == 201
        assert grant["capability_type"] == capability_type
        assert grant["issuer"] == "web-capability-approver"
        grants.append(grant)

    revoke_paths = [
        "/api/config/capabilities/",
        "/api/v1/config/capabilities/",
    ]
    for grant, path, role in zip(grants, revoke_paths, ("operator", "break_glass"), strict=True):
        status, revoked, _ = call(
            server,
            path + grant["grant_id"] + "/revoke",
            payload={"reason": "emergency capability revoke"},
            headers=authorization(role),
        )
        assert status == 200 and revoked["status"] == "revoked"
    records = server.capabilities.list(server.kernel.subject_id)
    assert [record.status for record in records] == ["revoked", "revoked"]
    assert (
        CapabilityIntegrity(server.kernel.database).verify(server.kernel.subject_id)[
            "capability_grants"
        ]
        == 2
    )


def test_default_capability_grant_mode_preserves_operator_access_and_uses_authenticated_issuer(
    server: NoyraHTTPServer,
) -> None:
    assert not server.settings.capability_grants_require_separate_token
    payload = {
        "capability_type": "web_read",
        "scope": {"hosts": ["example.test"]},
        "issuer": "forged-admin-label",
        "rate_limit_per_hour": 5,
        "side_effect": False,
    }
    status, grant, _ = call(
        server,
        "/api/v1/config/capabilities",
        payload=payload,
        headers=authorization("operator"),
    )
    assert status == 201 and grant["issuer"] == "web-operator"
    assert call(server, "/api/config/capabilities", headers=authorization("operator"))[0] == 200


@pytest.mark.parametrize(
    ("enabled", "token", "message"),
    [
        (True, None, "configured together"),
        (False, "dedicated-test-token-" + "t" * 40, "configured together"),
        (True, TOKENS["operator"], "must be distinct"),
        (True, "short", "at least 32"),
    ],
)
@pytest.mark.parametrize(
    ("flag", "secret"),
    [
        ("capability_grants_require_separate_token", "capability_approver_token"),
        ("upgrade_start_require_separate_token", "upgrade_approver_token"),
    ],
)
def test_separate_approval_requires_valid_configuration(
    tmp_path: Path, flag: str, secret: str, enabled: bool, token: str | None, message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        ServiceSettings.model_validate(
            {
                "data_dir": tmp_path,
                "subject_id": "approval-role-config",
                "genesis_hash": content_hash("approval-role-config"),
                "operator_token": TOKENS["operator"],
                flag: enabled,
                secret: token,
            }
        )


def test_dedicated_roles_cannot_reuse_the_same_token(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="must be distinct"):
        ServiceSettings(
            data_dir=tmp_path,
            subject_id="approval-role-config",
            genesis_hash=content_hash("approval-role-config"),
            capability_grants_require_separate_token=True,
            capability_approver_token=SecretStr(CAPABILITY_APPROVER_TOKEN),
            upgrade_start_require_separate_token=True,
            upgrade_approver_token=SecretStr(CAPABILITY_APPROVER_TOKEN),
        )


def test_approval_roles_load_protected_files_and_systemd_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_credentials import _private_file

    capability_path = _private_file(tmp_path / "capability-approver", CAPABILITY_APPROVER_TOKEN)
    _private_file(tmp_path / "upgrade-approver", UPGRADE_APPROVER_TOKEN)
    for variable in (
        "NOYRA_ADMIN_TOKEN",
        "NOYRA_READ_TOKEN",
        "NOYRA_OPERATOR_TOKEN_FILE",
        "NOYRA_OPERATOR_TOKEN_CREDENTIAL",
        "NOYRA_EXPORT_TOKEN",
        "NOYRA_BREAK_GLASS_TOKEN",
        "NOYRA_CAPABILITY_APPROVER_TOKEN",
        "NOYRA_CAPABILITY_APPROVER_TOKEN_CREDENTIAL",
        "NOYRA_UPGRADE_APPROVER_TOKEN",
        "NOYRA_UPGRADE_APPROVER_TOKEN_FILE",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("NOYRA_PROFILE", "development")
    monkeypatch.setenv("NOYRA_OPERATOR_TOKEN", TOKENS["operator"])
    monkeypatch.setenv("NOYRA_CAPABILITY_GRANTS_REQUIRE_SEPARATE_TOKEN", "true")
    monkeypatch.setenv("NOYRA_CAPABILITY_APPROVER_TOKEN_FILE", str(capability_path))
    monkeypatch.setenv("NOYRA_UPGRADE_START_REQUIRE_SEPARATE_TOKEN", "true")
    monkeypatch.setenv("NOYRA_UPGRADE_APPROVER_TOKEN_CREDENTIAL", "upgrade-approver")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    settings = ServiceSettings.from_env()
    assert settings.capability_grants_require_separate_token
    assert settings.capability_approver_token == SecretStr(CAPABILITY_APPROVER_TOKEN)
    assert settings.upgrade_start_require_separate_token
    assert settings.upgrade_approver_token == SecretStr(UPGRADE_APPROVER_TOKEN)


WALLET_POLICY_TOKEN = "synthetic-wallet-policy-" + "y" * 40


WALLET_POLICY_BEARER = {"Authorization": f"Bearer {WALLET_POLICY_TOKEN}"}


@pytest.fixture
def separate_wallet_server(tmp_path: Path) -> Iterator[NoyraHTTPServer]:
    settings = ServiceSettings(
        data_dir=tmp_path,
        subject_id="wallet-role-contract",
        genesis_hash=content_hash("wallet-role-contract"),
        port=0,
        admin_token=SecretStr(TOKENS["admin"]),
        operator_token=SecretStr(TOKENS["operator"]),
        read_token=SecretStr(TOKENS["read"]),
        export_token=SecretStr(TOKENS["export"]),
        break_glass_token=SecretStr(TOKENS["break_glass"]),
        wallet_policy_require_separate_token=True,
        wallet_policy_token=SecretStr(WALLET_POLICY_TOKEN),
    )
    kernel = SubjectKernel(tmp_path / "noyra.sqlite3", settings.subject_id, settings.genesis_hash)
    kernel.boot()
    kernel.orient()
    kernel.activate()
    http = NoyraHTTPServer(kernel, settings)
    http.start()
    try:
        yield http
    finally:
        http.close()
        kernel.close()


@pytest.mark.parametrize(
    ("enabled", "token", "message"),
    [
        (True, None, "configured together"),
        (False, WALLET_POLICY_TOKEN, "configured together"),
        (True, TOKENS["operator"], "must be distinct"),
        (True, "short", "at least 32"),
        (True, "replace-with-at-least-32-random-characters", "non-placeholder"),
    ],
)
def test_wallet_policy_configuration_rejects_incomplete_or_invalid_separation(
    tmp_path: Path, enabled: bool, token: str | None, message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        ServiceSettings(
            data_dir=tmp_path,
            subject_id="wallet-role-contract",
            genesis_hash=content_hash("wallet-role-contract"),
            operator_token=SecretStr(TOKENS["operator"]),
            wallet_policy_require_separate_token=enabled,
            wallet_policy_token=SecretStr(token) if token is not None else None,
        )


def test_wallet_policy_configuration_loads_systemd_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_credentials import _private_file

    _private_file(tmp_path / "wallet-policy-token", WALLET_POLICY_TOKEN + "\n")
    monkeypatch.setenv("NOYRA_PROFILE", "development")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("NOYRA_WALLET_POLICY_REQUIRE_SEPARATE_TOKEN", "true")
    monkeypatch.setenv("NOYRA_WALLET_POLICY_TOKEN_CREDENTIAL", "wallet-policy-token")
    monkeypatch.delenv("NOYRA_WALLET_POLICY_TOKEN_FILE", raising=False)
    monkeypatch.delenv("NOYRA_WALLET_POLICY_TOKEN", raising=False)
    settings = ServiceSettings.from_env()
    assert settings.wallet_policy_require_separate_token
    assert settings.wallet_policy_token == SecretStr(WALLET_POLICY_TOKEN)


def _policy_audits(server: NoyraHTTPServer) -> list[tuple[str, str, str]]:
    with server.kernel.database.read_transaction() as connection:
        rows = connection.execute(
            "SELECT action,actor,payload_json FROM audit_records WHERE subject_id=? "
            "AND action IN ('wallet_payment_policy_updated','wallet_automation_updated') "
            "ORDER BY rowid",
            (server.kernel.subject_id,),
        ).fetchall()
    return [(row["action"], row["actor"], row["payload_json"]) for row in rows]


@pytest.mark.parametrize("prefix", ["/api/", "/api/v1/"])
def test_separate_wallet_policy_role_limits_all_policy_writes_and_other_permissions(
    separate_wallet_server: NoyraHTTPServer, prefix: str
) -> None:
    server = separate_wallet_server
    policy_path = prefix + "admin/wallet-policy"
    automation_path = prefix + "admin/wallet-automation"
    version = {"expected_version": 1}
    automation = {**version, "automation_enabled": True, "idempotency_key": "settings-update"}
    gated: list[tuple[str, dict[str, Any]]] = [
        (policy_path, version),
        (automation_path, automation),
        (automation_path + "/resume", version),
    ]
    for role in ("operator", "admin", "break_glass"):
        headers = authorization(role)
        assert call(server, policy_path, headers=headers)[0] == 200
        assert call(server, automation_path, headers=headers)[0] == 200
        for path, payload in gated:
            assert call(server, path, payload=payload, headers=headers)[:2] == (
                403,
                {"error": "wallet_policy_role_required"},
            )
    for role in ("anonymous", "read", "export", "unknown"):
        headers = authorization(role)
        for path in (policy_path, automation_path):
            assert call(server, path, headers=headers)[0] == 401
        for path, payload in [*gated, (automation_path + "/pause", version)]:
            assert call(server, path, payload=payload, headers=headers)[0] == 401
    for route in ("admin/wallet-ledger", "admin/export-jobs", "state/details"):
        assert call(server, prefix + route, headers=WALLET_POLICY_BEARER)[0] == 401
    assert (
        call(
            server,
            prefix + "admin/wallet-orders/missing/execute",
            payload={},
            headers=WALLET_POLICY_BEARER,
        )[0]
        == 401
    )
    assert call(server, "/admin/session", payload={"token": WALLET_POLICY_TOKEN})[0] == 401
    assert _policy_audits(server) == []
    assert call(server, automation_path, headers=WALLET_POLICY_BEARER)[0] == 200
    assert call(server, policy_path, headers=WALLET_POLICY_BEARER)[1]["policy_version"] == 1
    assert (
        call(server, policy_path, payload=version, headers=WALLET_POLICY_BEARER)[1][
            "policy_version"
        ]
        == 2
    )
    assert call(server, policy_path, payload=version, headers=WALLET_POLICY_BEARER)[0] == 409
    automation["expected_version"] = 2
    for _ in range(2):
        status, body, _ = call(
            server, automation_path, payload=automation, headers=WALLET_POLICY_BEARER
        )
        assert status == 200 and body["policy_version"] == 3
    rows = _policy_audits(server)
    assert [action for action, _, _ in rows] == [
        "wallet_payment_policy_updated",
        "wallet_payment_policy_updated",
        "wallet_automation_updated",
    ]
    assert {actor for _, actor, _ in rows} == {"web-wallet-policy"}
    assert all(WALLET_POLICY_TOKEN not in payload for _, _, payload in rows)


def test_separate_policy_preserves_emergency_pause_and_attributes_issuing_credential(
    separate_wallet_server: NoyraHTTPServer,
) -> None:
    server = separate_wallet_server
    status, login, cookie = call(server, "/admin/session", payload={"token": TOKENS["admin"]})
    assert status == 200
    browser = {"Cookie": cookie.split(";", 1)[0], "X-CSRF-Token": login["csrf_token"]}
    path = "/api/admin/wallet-automation"
    version = {"expected_version": 1}
    assert (
        call(server, path + "/pause", payload=version, headers={"Cookie": browser["Cookie"]})[0]
        == 401
    )
    for route in (path, path + "/resume", "/api/admin/wallet-policy"):
        assert call(server, route, payload=version, headers=browser)[0] == 403
    assert (
        call(
            server, path + "/pause", payload={**version, "emergency_paused": False}, headers=browser
        )[0]
        == 400
    )
    status, paused, _ = call(server, path + "/pause", payload=version, headers=browser)
    assert status == 200 and paused["emergency_paused"] and paused["policy_version"] == 2
    resume = {"expected_version": 2, "idempotency_key": "policy-resume"}
    assert (
        call(server, path + "/resume", payload=resume, headers=authorization("operator"))[0] == 403
    )
    status, resumed, _ = call(
        server, path + "/resume", payload=resume, headers={**browser, **WALLET_POLICY_BEARER}
    )
    assert status == 200 and not resumed["emergency_paused"] and resumed["policy_version"] == 3
    assert [
        actor
        for action, actor, _ in _policy_audits(server)
        if action == "wallet_automation_updated"
    ] == ["web-admin", "web-wallet-policy"]


def test_wallet_policy_single_operator_compatibility_remains_available(
    server: NoyraHTTPServer,
) -> None:
    path = "/api/v1/admin/wallet-automation"
    headers = authorization("operator")
    for expected_version, route in enumerate(("/pause", "/resume"), start=1):
        status, body, _ = call(
            server, path + route, payload={"expected_version": expected_version}, headers=headers
        )
        assert status == 200 and body["emergency_paused"] is (route == "/pause")
    assert (
        call(
            server, "/api/v1/admin/wallet-policy", payload={"expected_version": 3}, headers=headers
        )[0]
        == 200
    )
    assert {actor for _, actor, _ in _policy_audits(server)} == {"web-operator"}
