"""Bind archive verification to the exact locally stored package used by a plan."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from gitferry.application_package import PackageArtifact, PackageError
from gitferry.package_archive import (
    ArchiveEvidence,
    ArchivePolicy,
    ArchiveTrustError,
    envelope_context,
    transport_purpose,
)
from gitferry.state_store import StateStore
from gitferry.transport_envelope import verify_envelope
from gitferry.transport_trust import TransportTrust, load_signing_key


def configured_signing_key() -> Ed25519PrivateKey:
    reference = os.environ.get("GITFERRY_SIGNING_KEY_FILE")
    if not reference:
        raise ArchiveTrustError("configure a local signing key file before exporting")
    return load_signing_key(Path(reference))


def archive_policy(store: StateStore) -> ArchivePolicy:
    trust = TransportTrust(store)
    return ArchivePolicy(trust.lookup, trust.allow_legacy)


def record_archive_evidence(
    connection: sqlite3.Connection,
    package_ref: str,
    artifact: PackageArtifact,
    evidence: ArchiveEvidence,
) -> None:
    facts = (
        artifact.digest_sha256,
        evidence.archive_sha256,
        evidence.purpose,
        evidence.envelope,
        evidence.signature,
    )
    row = _lookup_evidence(connection, package_ref)
    if row is not None:
        if tuple(row) != facts:
            raise ArchiveTrustError("stored package reference has different verified archive bytes")
        return
    connection.execute(
        "INSERT INTO transport_archive_evidence "
        "(package_ref,package_digest,archive_sha256,purpose,envelope,signature) "
        "VALUES (?,?,?,?,?,?)",
        (package_ref, *facts),
    )


def _lookup_evidence(connection: sqlite3.Connection, package_ref: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT package_digest,archive_sha256,purpose,envelope,signature "
        "FROM transport_archive_evidence WHERE package_ref=?",
        (package_ref,),
    ).fetchone()
    return row


def verify_package_trust(
    store: StateStore, connection: sqlite3.Connection, package_ref: str, artifact: PackageArtifact
) -> dict[str, Any]:
    row = _lookup_evidence(connection, package_ref)
    if row is None:
        raise ArchiveTrustError("verify the original archive through trusted local intake first")
    purpose = transport_purpose(artifact.document)
    if (row["package_digest"], row["purpose"]) != (artifact.digest_sha256, purpose):
        raise ArchiveTrustError("stored package does not match its verified archive")
    trust = TransportTrust(store)
    summary = {"purpose": purpose, "archive_sha256": row["archive_sha256"]}
    try:
        if row["envelope"] is None:
            trust.allow_legacy(row["archive_sha256"], purpose, connection=connection)
            return {**summary, "status": "legacy"}
        signed = verify_envelope(
            row["envelope"],
            row["signature"],
            lambda identifier, scope: trust.lookup(identifier, scope, connection=connection),
            purpose=purpose,
        )
        if signed.files != artifact.files or signed.package != envelope_context(artifact.document):
            raise ArchiveTrustError("stored package differs from its signed inventory or context")
        return {**summary, "status": "signed", "key_id": signed.key_id}
    except PackageError as exc:
        raise ArchiveTrustError("current local policy does not trust this archive") from exc
