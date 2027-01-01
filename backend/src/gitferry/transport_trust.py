"""Local, purpose-scoped trust decisions for signed transport packages."""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from gitferry.application_package import PackageError
from gitferry.operations import ExecutorBusy, acquire_writer_lock, release_writer_lock
from gitferry.state_codec import now
from gitferry.state_store import StateStore

_PURPOSES = frozenset({"provision", "return"})
_KEY_BYTES = 32
_MAX_KEY_FILE_BYTES = 16 * 1024


class TransportTrustError(PackageError):
    """A local trust decision or key input is invalid or unavailable."""


class TransportTrustBusy(TransportTrustError):
    """A remote write currently holds the shared local writer lock."""


def _purpose(value: str) -> str:
    if value not in _PURPOSES:
        raise TransportTrustError("unsupported transport trust purpose")
    return value


def _digest(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise TransportTrustError(f"invalid {field}")
    return value


def public_key_id(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return hashlib.sha256(raw).hexdigest()


class TransportTrust:
    """Explicit, durable trust policy scoped to one local SQLite store."""

    def __init__(self, store: StateStore):
        self.store = store

    def lookup(
        self,
        key_id: str,
        purpose: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Ed25519PublicKey:
        key_id = _digest(key_id, "transport signer key id")
        purpose = _purpose(purpose)
        if connection is None:
            with self.store.read_connection() as read_connection:
                row = read_connection.execute(
                    "SELECT public_key FROM transport_trusted_signers "
                    "WHERE key_id = ? AND purpose = ? AND status = 'approved'",
                    (key_id, purpose),
                ).fetchone()
        else:
            row = connection.execute(
                "SELECT public_key FROM transport_trusted_signers "
                "WHERE key_id = ? AND purpose = ? AND status = 'approved'",
                (key_id, purpose),
            ).fetchone()
        if row is None:
            raise TransportTrustError("transport signer is not approved for this purpose")
        raw = bytes(row[0])
        if hashlib.sha256(raw).hexdigest() != key_id:
            raise TransportTrustError("stored transport signer identity is inconsistent")
        return Ed25519PublicKey.from_public_bytes(raw)

    def trust_signer(self, public_key: Ed25519PublicKey, purpose: str) -> str:
        purpose = _purpose(purpose)
        if not isinstance(public_key, Ed25519PublicKey):
            raise TransportTrustError("transport signer must be an Ed25519 public key")
        raw = public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        key_id = hashlib.sha256(raw).hexdigest()
        with self.store.transaction() as connection:
            row = connection.execute(
                "SELECT status, public_key FROM transport_trusted_signers "
                "WHERE key_id = ? AND purpose = ?",
                (key_id, purpose),
            ).fetchone()
            if row is not None:
                if row["status"] != "approved" or bytes(row["public_key"]) != raw:
                    raise TransportTrustError("revoked transport signer cannot be trusted again")
                return key_id
            created_at = now()
            connection.execute(
                "INSERT INTO transport_trusted_signers "
                "(key_id, purpose, public_key, status, created_at, revoked_at) "
                "VALUES (?, ?, ?, 'approved', ?, NULL)",
                (key_id, purpose, raw, created_at),
            )
            connection.execute(
                "INSERT INTO transport_trust_events "
                "(key_id, purpose, action, public_key, created_at) "
                "VALUES (?, ?, 'approved', ?, ?)",
                (key_id, purpose, raw, created_at),
            )
        return key_id

    def revoke_signer(self, key_id: str, purpose: str) -> None:
        key_id = _digest(key_id, "transport signer key id")
        purpose = _purpose(purpose)
        with transport_writer_lock(self.store):
            with self.store.transaction() as connection:
                row = connection.execute(
                    "SELECT status, public_key FROM transport_trusted_signers "
                    "WHERE key_id = ? AND purpose = ?",
                    (key_id, purpose),
                ).fetchone()
                if row is None:
                    raise TransportTrustError("transport signer is not known for this purpose")
                if row["status"] == "revoked":
                    return
                revoked_at = now()
                raw = bytes(row["public_key"])
                connection.execute(
                    "UPDATE transport_trusted_signers SET status = 'revoked', revoked_at = ? "
                    "WHERE key_id = ? AND purpose = ? AND status = 'approved'",
                    (revoked_at, key_id, purpose),
                )
                connection.execute(
                    "INSERT INTO transport_trust_events "
                    "(key_id, purpose, action, public_key, created_at) "
                    "VALUES (?, ?, 'revoked', ?, ?)",
                    (key_id, purpose, raw, revoked_at),
                )

    def approve_legacy(self, archive_sha256: str, purpose: str) -> None:
        archive_sha256 = _digest(archive_sha256, "legacy archive SHA-256")
        purpose = _purpose(purpose)
        with self.store.transaction() as connection:
            exists = connection.execute(
                "SELECT 1 FROM transport_legacy_approvals WHERE archive_sha256 = ? AND purpose = ?",
                (archive_sha256, purpose),
            ).fetchone()
            if exists is not None:
                return
            approved_at = now()
            connection.execute(
                "INSERT INTO transport_legacy_approvals "
                "(archive_sha256, purpose, approved_at) VALUES (?, ?, ?)",
                (archive_sha256, purpose, approved_at),
            )
            connection.execute(
                "INSERT INTO transport_legacy_events "
                "(archive_sha256, purpose, action, created_at) "
                "VALUES (?, ?, 'approved', ?)",
                (archive_sha256, purpose, approved_at),
            )

    def allow_legacy(
        self,
        archive_sha256: str,
        purpose: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        archive_sha256 = _digest(archive_sha256, "legacy archive SHA-256")
        purpose = _purpose(purpose)
        if connection is None:
            with self.store.read_connection() as read_connection:
                approved = read_connection.execute(
                    "SELECT 1 FROM transport_legacy_approvals "
                    "WHERE archive_sha256 = ? AND purpose = ?",
                    (archive_sha256, purpose),
                ).fetchone()
        else:
            approved = connection.execute(
                "SELECT 1 FROM transport_legacy_approvals WHERE archive_sha256 = ? AND purpose = ?",
                (archive_sha256, purpose),
            ).fetchone()
        if approved is None:
            raise TransportTrustError("legacy archive is not approved for this purpose")

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        with self.store.read_connection() as connection:
            signers = [
                {
                    "key_id": row["key_id"],
                    "purpose": row["purpose"],
                    "public_key": bytes(row["public_key"]),
                    "status": row["status"],
                }
                for row in connection.execute(
                    "SELECT key_id, purpose, public_key, status "
                    "FROM transport_trusted_signers ORDER BY key_id, purpose"
                )
            ]
            legacy = [
                {"archive_sha256": row["archive_sha256"], "purpose": row["purpose"]}
                for row in connection.execute(
                    "SELECT archive_sha256, purpose FROM transport_legacy_approvals "
                    "ORDER BY archive_sha256, purpose"
                )
            ]
        return {"signers": signers, "legacy": legacy}

    def public_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        snapshot = self.snapshot()
        for signer in snapshot["signers"]:
            signer["public_key"] = base64.b64encode(signer["public_key"]).decode("ascii")
        return snapshot


@contextmanager
def transport_writer_lock(store: StateStore) -> Iterator[None]:
    """Serialize a trust-sensitive decision with revocation and execution."""
    try:
        descriptor = acquire_writer_lock(store)
    except ExecutorBusy as error:
        raise TransportTrustBusy("a local write is in progress") from error
    try:
        yield
    finally:
        release_writer_lock(descriptor)


def load_signing_key(path: Path) -> Ed25519PrivateKey:
    """Load a private PKCS8 PEM only from a private regular no-follow file."""
    path = Path(path)
    if not hasattr(os, "O_NOFOLLOW"):
        raise TransportTrustError("safe no-follow key loading is unavailable")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise TransportTrustError("signing key file is unavailable") from error
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _MAX_KEY_FILE_BYTES:
            raise TransportTrustError("signing key must be a bounded regular file")
        if metadata.st_mode & 0o077 or not metadata.st_mode & 0o400:
            raise TransportTrustError("signing key file permissions must be private")
        chunks = bytearray()
        while len(chunks) <= _MAX_KEY_FILE_BYTES:
            chunk = os.read(descriptor, min(4096, _MAX_KEY_FILE_BYTES + 1 - len(chunks)))
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > _MAX_KEY_FILE_BYTES:
            raise TransportTrustError("signing key file is too large")
    finally:
        os.close(descriptor)
    if not chunks.startswith(b"-----BEGIN PRIVATE KEY-----"):
        raise TransportTrustError("signing key must use unencrypted PKCS8 PEM")
    try:
        key = serialization.load_pem_private_key(bytes(chunks), password=None)
    except (TypeError, ValueError) as error:
        raise TransportTrustError("signing key PEM is invalid") from error
    if not isinstance(key, Ed25519PrivateKey):
        raise TransportTrustError("signing key must be Ed25519")
    return key
