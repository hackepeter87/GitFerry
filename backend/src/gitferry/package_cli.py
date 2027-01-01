"""File-only package inspection and transport; receipt grants no execution rights."""

from __future__ import annotations

import argparse
import json
import os
import stat
import tempfile
from pathlib import Path

from gitferry.application_package import PackageArtifact, PackageError, inspect_package
from gitferry.connection_profiles import _identifier
from gitferry.package_archive import ArchiveEvidence, receive_package_archive, write_package_archive
from gitferry.package_trust import archive_policy, configured_signing_key, record_archive_evidence
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore, StateStoreError
from gitferry.transport_trust import TransportTrust, transport_writer_lock


def configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="package_action", required=True)
    verify = actions.add_parser("verify")
    verify.add_argument("path", type=Path)
    pack = actions.add_parser("pack")
    pack.add_argument("path", type=Path)
    pack.add_argument("--output", type=Path, required=True)
    receive = actions.add_parser("receive")
    receive.add_argument("path", type=Path)
    receive.add_argument("--output", type=Path, required=True)
    receive.add_argument("--max-bytes", type=int, default=64 * 1024**3)
    receive.add_argument("--database", type=Path)
    receive.add_argument("--revalidate-existing", action="store_true")
    trust = actions.add_parser("trust")
    trust.add_argument("--database", type=Path, required=True)
    commands = trust.add_subparsers(dest="trust_action", required=True)
    commands.add_parser("list")
    for action, field in (
        ("approve-signer", "public_key"),
        ("revoke-signer", "key_id"),
        ("approve-legacy", "sha256"),
    ):
        command = commands.add_parser(action)
        command.add_argument("purpose", choices=["provision", "return"])
        command.add_argument(field)


def report(artifact: PackageArtifact) -> dict[str, object]:
    document = artifact.document
    return {
        "status": "validated-files-only",
        "package_id": document["package_id"],
        "digest_sha256": artifact.digest_sha256,
        "sender": document["sender"],
        "recipient": document["recipient"],
        "repositories": [item["repository"] for item in document["repositories"]],
        "files": len(artifact.files),
        "bytes": sum(size for size, _ in artifact.files.values()),
        "inventory_complete": document["inventory_complete"],
        "limitations": document["limitations"],
        "execution_authorized": False,
    }


def execute(args: argparse.Namespace) -> int:
    try:
        if args.package_action == "trust":
            result = _manage_trust(args)
        elif args.package_action == "receive":
            result = report(_receive(args))
        else:
            artifact = inspect_package(args.path)
            if args.package_action == "pack":
                write_package_archive(args.path, args.output, signing_key=configured_signing_key())
            result = report(artifact)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, StateStoreError):
        print(
            json.dumps({"status": "failed", "error": "Package validation or file transfer failed"})
        )
        return 2


def _receive(args: argparse.Namespace) -> PackageArtifact:
    paths = RuntimePaths.from_environment()
    store = StateStore(args.database or paths.state_database)
    managed = args.output.parent.resolve() == paths.package_directory.resolve()
    if managed:
        _identifier(args.output.name)
    if args.revalidate_existing and not managed:
        raise PackageError("revalidation requires a managed package reference")

    def remember(artifact: PackageArtifact, evidence: ArchiveEvidence) -> None:
        with store.transaction() as connection:
            record_archive_evidence(connection, args.output.name, artifact, evidence)

    scratch_root = paths.work_directory if managed else None
    with tempfile.TemporaryDirectory(prefix="gitferry-receive-", dir=scratch_root) as temporary:
        snapshot = Path(temporary) / "archive.zip"
        _snapshot_archive(args.path, snapshot, args.max_bytes)
        if args.revalidate_existing:
            return _revalidate_existing(
                store, snapshot, args.output, Path(temporary) / "validated", args.max_bytes
            )
        return receive_package_archive(
            snapshot,
            args.output,
            max_bytes=args.max_bytes,
            policy=archive_policy(store),
            before_trusted_publish=remember if managed else None,
        )


def _revalidate_existing(
    store: StateStore, snapshot: Path, destination: Path, staging: Path, max_bytes: int
) -> PackageArtifact:
    """Bind verified archive evidence to already published, byte-identical CLI files."""
    proofs: list[ArchiveEvidence] = []

    def collect(_artifact: PackageArtifact, evidence: ArchiveEvidence) -> None:
        proofs.append(evidence)

    with transport_writer_lock(store):
        with store.read_connection() as connection:
            if connection.execute(
                "SELECT 1 FROM package_uploads WHERE upload_id=?", (destination.name,)
            ).fetchone():
                raise PackageError("resume the saved upload through package intake")
        previous = inspect_package(destination)
        verified = receive_package_archive(
            snapshot,
            staging,
            max_bytes=max_bytes,
            policy=archive_policy(store),
            before_trusted_publish=collect,
        )
        if len(proofs) != 1 or previous.files != verified.files:
            raise PackageError("verified archive differs from the published package files")
        with store.transaction() as connection:
            record_archive_evidence(connection, destination.name, previous, proofs[0])
        return previous


def _snapshot_archive(source: Path, destination: Path, limit: int) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(source, flags)
    with os.fdopen(descriptor, "rb") as incoming:
        details = os.fstat(incoming.fileno())
        if not stat.S_ISREG(details.st_mode) or not 0 < details.st_size <= limit:
            raise PackageError("source archive is not a bounded regular file")
        with destination.open("xb") as snapshot:
            count = 0
            while chunk := incoming.read(min(1024 * 1024, limit - count + 1)):
                count += len(chunk)
                if count > limit:
                    raise PackageError("archive exceeds byte limit")
                snapshot.write(chunk)


def _manage_trust(args: argparse.Namespace) -> dict[str, object]:
    from base64 import b64decode

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    trust = TransportTrust(StateStore(args.database))
    if args.trust_action == "approve-signer":
        key = Ed25519PublicKey.from_public_bytes(b64decode(args.public_key, validate=True))
        trust.trust_signer(key, args.purpose)
    elif args.trust_action == "revoke-signer":
        trust.revoke_signer(args.key_id, args.purpose)
    elif args.trust_action == "approve-legacy":
        trust.approve_legacy(args.sha256, args.purpose)
    return dict(trust.public_snapshot())
