from __future__ import annotations

import base64
import hashlib
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gitferry.auth import AuthService
from gitferry.auth_api import (
    AuthBoundaryError,
    AuthCookieSettings,
    auth_error_response,
    create_auth_router,
)
from gitferry.operations import OperationExecutor
from gitferry.state_store import StateStore
from gitferry.transport_trust import (
    TransportTrust,
    TransportTrustBusy,
    TransportTrustError,
    load_signing_key,
    public_key_id,
)
from gitferry.transport_trust_api import create_transport_trust_router


def store(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "state.sqlite3")


def public_key() -> Ed25519PublicKey:
    return Ed25519PrivateKey.generate().public_key()


def test_signer_trust_is_purpose_scoped_persistent_and_revocation_is_audited(
    tmp_path: Path,
) -> None:
    state = store(tmp_path)
    trust = TransportTrust(state)
    key = public_key()
    key_id = trust.trust_signer(key, "provision")
    assert key_id == public_key_id(key)
    assert trust.lookup(key_id, "provision").public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ) == key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    with pytest.raises(TransportTrustError, match="not approved"):
        trust.lookup(key_id, "return")
    with pytest.raises(TransportTrustError, match="not approved"):
        trust.allow_legacy("a" * 64, "provision")

    reopened = TransportTrust(StateStore(state.path))
    assert reopened.snapshot()["signers"] == [
        {
            "key_id": key_id,
            "purpose": "provision",
            "public_key": key.public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            ),
            "status": "approved",
        }
    ]
    reopened.revoke_signer(key_id, "provision")
    reopened.revoke_signer(key_id, "provision")
    assert reopened.snapshot()["signers"][0]["status"] == "revoked"
    with pytest.raises(TransportTrustError, match="not approved"):
        reopened.lookup(key_id, "provision")
    with pytest.raises(TransportTrustError, match="cannot be trusted again"):
        reopened.trust_signer(key, "provision")
    with state.read_connection() as connection:
        events = connection.execute(
            "SELECT action FROM transport_trust_events ORDER BY event_id"
        ).fetchall()
    assert [row[0] for row in events] == ["approved", "revoked"]


def test_legacy_approval_is_exact_per_archive_and_purpose_with_event(
    tmp_path: Path,
) -> None:
    state = store(tmp_path)
    trust = TransportTrust(state)
    archive = hashlib.sha256(b"synthetic archive").hexdigest()
    trust.approve_legacy(archive, "return")
    trust.approve_legacy(archive, "return")
    trust.allow_legacy(archive, "return")
    with pytest.raises(TransportTrustError, match="not approved"):
        trust.allow_legacy(archive, "provision")
    with pytest.raises(TransportTrustError, match="invalid"):
        trust.allow_legacy(archive.upper(), "return")
    assert trust.snapshot()["legacy"] == [{"archive_sha256": archive, "purpose": "return"}]
    with state.read_connection() as connection:
        events = connection.execute("SELECT action FROM transport_legacy_events").fetchall()
    assert [row[0] for row in events] == ["approved"]


def test_trust_checks_can_share_an_admission_transaction(tmp_path: Path) -> None:
    state = store(tmp_path)
    trust = TransportTrust(state)
    key = public_key()
    key_id = trust.trust_signer(key, "provision")
    archive = "b" * 64
    trust.approve_legacy(archive, "return")
    with state.transaction() as connection:
        assert trust.lookup(key_id, "provision", connection=connection)
        trust.allow_legacy(archive, "return", connection=connection)


def test_revocation_uses_shared_writer_lock_without_recovery(tmp_path: Path) -> None:
    state = store(tmp_path)
    trust = TransportTrust(state)
    key_id = trust.trust_signer(public_key(), "provision")
    with OperationExecutor(state, "synthetic-test-writer"):
        with pytest.raises(TransportTrustBusy):
            trust.revoke_signer(key_id, "provision")
    assert trust.snapshot()["signers"][0]["status"] == "approved"


def test_signing_key_loader_requires_private_regular_nofollow_pkcs8(
    tmp_path: Path,
) -> None:
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = tmp_path / "synthetic-ed25519.pem"
    path.write_bytes(pem)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    loaded = load_signing_key(path)
    assert loaded.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    ) == key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )

    path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
    with pytest.raises(TransportTrustError, match="permissions"):
        load_signing_key(path)

    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    symlink = tmp_path / "signer-link.pem"
    symlink.symlink_to(path)
    with pytest.raises(TransportTrustError, match="unavailable"):
        load_signing_key(symlink)

    oversized = tmp_path / "oversized.pem"
    oversized.write_bytes(b"x" * (16 * 1024 + 1))
    oversized.chmod(stat.S_IRUSR | stat.S_IWUSR)
    with pytest.raises(TransportTrustError, match="bounded regular file"):
        load_signing_key(oversized)


def test_transport_trust_api_requires_admin_session_and_csrf(tmp_path: Path) -> None:
    state = store(tmp_path)
    auth = AuthService(state, clock=lambda: datetime(2026, 11, 20, tzinfo=UTC))
    auth.bootstrap_admin("synthetic.admin", "synthetic passphrase")
    settings = AuthCookieSettings(secure=False)
    application = FastAPI()
    application.state.auth = auth
    application.add_exception_handler(
        AuthBoundaryError, lambda _request, error: auth_error_response(error)
    )
    application.include_router(create_auth_router(settings))
    application.include_router(create_transport_trust_router(settings))
    client = TestClient(application, base_url="http://testserver")

    assert client.get("/api/v1/transport-trust").status_code == 401
    logged_in = client.post(
        "/api/v1/auth/login",
        json={"username": "synthetic.admin", "password": "synthetic passphrase"},
        headers={"sec-fetch-site": "same-origin"},
    )
    assert logged_in.status_code == 200
    key = public_key()
    raw = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    encoded = base64.b64encode(raw).decode("ascii")
    body = {"purpose": "provision", "public_key": encoded}
    assert client.post("/api/v1/transport-trust/signers", json=body).status_code == 403
    response = client.post(
        "/api/v1/transport-trust/signers",
        json=body,
        headers={"x-gitferry-csrf": client.cookies["gitferry_csrf"]},
    )
    assert response.status_code == 200
    assert response.json()["signers"][0] == {
        "key_id": public_key_id(key),
        "purpose": "provision",
        "public_key": encoded,
        "status": "approved",
    }


def test_revocation_through_database_alias_uses_existing_writer_lock(tmp_path):
    from gitferry.operations import OperationExecutor
    from gitferry.transport_trust import TransportTrustBusy

    state = StateStore(tmp_path / "state.sqlite3")
    trust = TransportTrust(state)
    key = Ed25519PrivateKey.generate()
    identifier = trust.trust_signer(key.public_key(), "return")
    alias = tmp_path / "alias.sqlite3"
    alias.symlink_to(state.path)
    aliased = TransportTrust(StateStore(alias))
    with OperationExecutor(state, "held-plan"), pytest.raises(TransportTrustBusy):
        aliased.revoke_signer(identifier, "return")
    aliased.revoke_signer(identifier, "return")
    with pytest.raises(TransportTrustError):
        trust.lookup(identifier, "return")
