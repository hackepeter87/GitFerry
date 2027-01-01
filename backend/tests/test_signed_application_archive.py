from __future__ import annotations

import hashlib
from argparse import ArgumentParser
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from gitferry import package_archive, package_cli
from gitferry.application_package import write_package
from gitferry.package_archive import (
    ArchiveTrustError,
    receive_package_archive,
    write_package_archive,
)
from gitferry.package_trust import archive_policy, verify_package_trust
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
from gitferry.transport_envelope import ENVELOPE_NAME, SIGNATURE_NAME, key_id
from gitferry.transport_trust import TransportTrust
from test_application_package import with_metadata


def _fixture(tmp_path: Path, version: int = 2):
    source = tmp_path / "source"
    descriptor, _ = with_metadata(source, version)
    original = write_package(source, descriptor)
    paths = RuntimePaths(tmp_path / "target.sqlite3", tmp_path / "packages", tmp_path / "work")
    paths.package_directory.mkdir()
    paths.work_directory.mkdir()
    return (
        source,
        original,
        PackageUploads(StateStore(paths.state_database), paths, require_trust=True),
    )


def _upload(service: PackageUploads, path: Path, upload_id: str = "received"):
    with service.receiving(upload_id, path.stat().st_size) as sink, path.open("rb") as stream:
        while chunk := stream.read(1024):
            sink.write(chunk)
        return sink.finish()


def _archive_rewrite(source: Path, target: Path, changes: dict[str, bytes | None]) -> None:
    with ZipFile(source) as incoming, ZipFile(target, "x", compression=ZIP_STORED) as output:
        for name in incoming.namelist():
            replacement = changes.pop(name, incoming.read(name))
            if replacement is not None:
                output.writestr(name, replacement)
        for name, value in changes.items():
            if value is not None:
                output.writestr(name, value)


@pytest.mark.parametrize("version", [1, 2])
def test_signed_receive_preserves_exact_manifest_bytes_and_current_trust(tmp_path, version):
    source, original, service = _fixture(tmp_path, version)
    key = Ed25519PrivateKey.generate()
    archive = tmp_path / "signed.zip"
    write_package_archive(source, archive, signing_key=key)
    trust = TransportTrust(service.state)
    with pytest.raises(ArchiveTrustError):
        _upload(service, archive)
    assert list(service.paths.package_directory.iterdir()) == []
    trust.trust_signer(key.public_key(), "return")
    with pytest.raises(ArchiveTrustError):
        service.resume("received")
    assert list(service.paths.package_directory.iterdir()) == []
    trust.trust_signer(key.public_key(), "provision")
    job = service.resume("received")
    assert job["summary"]["transport_trust"]["key_id"] == key_id(key.public_key())
    destination = service.paths.package_directory / "received"
    assert (source / "metadata/manifest.json").read_bytes() == (
        destination / "metadata/manifest.json"
    ).read_bytes()
    assert (source / "metadata/manifest.json.sha256").read_bytes() == (
        destination / "metadata/manifest.json.sha256"
    ).read_bytes()
    assert not (destination / ENVELOPE_NAME).exists()
    assert not (destination / SIGNATURE_NAME).exists()
    fresh_store = StateStore(service.state.path)
    TransportTrust(fresh_store).revoke_signer(key_id(key.public_key()), "provision")
    with fresh_store.read_connection() as connection, pytest.raises(ArchiveTrustError):
        verify_package_trust(fresh_store, connection, "received", original)
    with pytest.raises(ArchiveTrustError):
        service.resume("received")


@pytest.mark.parametrize("change", ["payload", "signature", "missing", "extra", "removed-envelope"])
def test_failed_signature_never_falls_back_to_legacy(tmp_path, change):
    source, _original, service = _fixture(tmp_path)
    key = Ed25519PrivateKey.generate()
    archive = tmp_path / "signed.zip"
    changed = tmp_path / "changed.zip"
    write_package_archive(source, archive, signing_key=key)
    with ZipFile(archive) as check:
        manifest = check.read("metadata/manifest.json")
        signature = check.read(SIGNATURE_NAME)
    changes = {
        "payload": {"metadata/manifest.json": b" " + manifest[1:]},
        "signature": {SIGNATURE_NAME: bytes([signature[0] ^ 1]) + signature[1:]},
        "missing": {"metadata/manifest.json": None},
        "extra": {"unused.txt": b"unbound"},
        "removed-envelope": {ENVELOPE_NAME: None},
    }
    _archive_rewrite(archive, changed, changes[change])
    trust = TransportTrust(service.state)
    trust.trust_signer(key.public_key(), "provision")
    trust.approve_legacy(hashlib.file_digest(changed.open("rb"), "sha256").hexdigest(), "provision")
    with pytest.raises(ArchiveTrustError):
        _upload(service, changed)
    assert list(service.paths.package_directory.iterdir()) == []
    with service.state.read_connection() as connection:
        for table in (
            "transport_archive_evidence",
            "package_receipts",
            "operations",
            "object_origins",
        ):
            assert connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0  # noqa: S608


def test_legacy_requires_explicit_approval_for_exact_archive_bytes(tmp_path):
    source, _original, service = _fixture(tmp_path)
    archive = tmp_path / "legacy.zip"
    write_package_archive(source, archive)
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    trust = TransportTrust(service.state)
    trust.approve_legacy(digest, "return")
    with pytest.raises(ArchiveTrustError):
        _upload(service, archive)
    trust.approve_legacy(digest, "provision")
    assert service.resume("received")["summary"]["transport_trust"] == {
        "purpose": "provision",
        "archive_sha256": digest,
        "status": "legacy",
    }
    repacked = tmp_path / "repacked.zip"
    with ZipFile(archive) as incoming, ZipFile(repacked, "x") as outgoing:
        for name in reversed(incoming.namelist()):
            outgoing.writestr(name, incoming.read(name))
    with pytest.raises(ArchiveTrustError):
        receive_package_archive(
            repacked, tmp_path / "repacked", policy=archive_policy(service.state)
        )


def _cli_receive(service, archive, monkeypatch, *, revalidate=False):
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(service.paths.package_directory))
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(service.paths.work_directory))
    destination = service.paths.package_directory / "received"
    parser = ArgumentParser()
    package_cli.configure(parser)
    argv = [
        "receive",
        str(archive),
        "--output",
        str(destination),
        "--database",
        str(service.state.path),
    ]
    if revalidate:
        argv.append("--revalidate-existing")
    return package_cli.execute(parser.parse_args(argv))


def test_approved_legacy_cli_package_can_keep_its_published_reference(tmp_path, monkeypatch):
    source, original, service = _fixture(tmp_path)
    old_archive = tmp_path / "original.zip"
    write_package_archive(source, old_archive)
    destination = service.paths.package_directory / "received"
    receive_package_archive(old_archive, destination)
    wrong_source = tmp_path / "wrong-source"
    wrong_descriptor, _ = with_metadata(wrong_source, 1)
    write_package(wrong_source, wrong_descriptor)
    wrong_archive = tmp_path / "wrong.zip"
    write_package_archive(wrong_source, wrong_archive)
    trust = TransportTrust(service.state)
    trust.approve_legacy(hashlib.sha256(wrong_archive.read_bytes()).hexdigest(), "provision")
    assert _cli_receive(service, wrong_archive, monkeypatch, revalidate=True) == 2
    with service.state.read_connection() as connection:
        assert not connection.execute("SELECT 1 FROM transport_archive_evidence").fetchone()
    assert _cli_receive(service, old_archive, monkeypatch, revalidate=True) == 2
    trust.approve_legacy(hashlib.sha256(old_archive.read_bytes()).hexdigest(), "provision")
    original_directory = destination.stat().st_ino
    assert _cli_receive(service, old_archive, monkeypatch, revalidate=True) == 0
    assert destination.stat().st_ino == original_directory
    with service.state.read_connection() as connection:
        assert verify_package_trust(service.state, connection, "received", original)["status"] == (
            "legacy"
        )


def test_interrupted_cli_publication_resumes_only_the_reserved_bytes(tmp_path, monkeypatch):
    source, _, service = _fixture(tmp_path)
    key, alternate_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    original, alternate = tmp_path / "original.zip", tmp_path / "alternate.zip"
    trust = TransportTrust(service.state)
    for archive, signer in ((original, key), (alternate, alternate_key)):
        trust.trust_signer(signer.public_key(), "provision")
        write_package_archive(source, archive, signing_key=signer)

    def stop_before_publish(_staging, _destination):
        raise OSError("synthetic archive publication failure")

    with monkeypatch.context() as fault:
        fault.setattr(package_archive, "_rename_noreplace", stop_before_publish)
        assert _cli_receive(service, original, fault) == 2
    destination = service.paths.package_directory / "received"
    assert not destination.exists()
    assert _cli_receive(service, alternate, monkeypatch) == 2
    assert not destination.exists()
    assert _cli_receive(service, original, monkeypatch) == 0
    assert destination.is_dir()


def test_upgraded_upload_recovers_existing_ref_only_after_exact_approval(tmp_path):
    source, original, service = _fixture(tmp_path)
    archive = tmp_path / "historical.zip"
    write_package_archive(source, archive)
    historical = PackageUploads(service.state, service.paths)
    job = _upload(historical, archive, "historical")
    published = service.paths.package_directory / "historical"
    inode = published.stat().st_ino
    archive_digest = job["archive_sha256"]
    assert job["summary"].get("transport_trust") is None
    with pytest.raises(ArchiveTrustError):
        service.resume("historical")
    TransportTrust(service.state).approve_legacy(archive_digest, "provision")
    restored = service.resume("historical")
    assert restored["package_ref"] == "historical"
    assert restored["package_digest"] == original.digest_sha256
    assert restored["summary"]["transport_trust"]["status"] == "legacy"
    assert published.stat().st_ino == inode


def test_signed_archive_preserves_long_package_id(tmp_path):
    source = tmp_path / "source"
    descriptor, _ = with_metadata(source, 2)
    descriptor["package_id"] = "a" * 128
    source_package = write_package(source, descriptor)
    state = StateStore(tmp_path / "recipient.sqlite3")
    key = Ed25519PrivateKey.generate()
    TransportTrust(state).trust_signer(key.public_key(), "provision")
    archive = tmp_path / "signed.zip"
    write_package_archive(source, archive, signing_key=key)
    received = receive_package_archive(archive, tmp_path / "received", policy=archive_policy(state))
    assert received.digest_sha256 == source_package.digest_sha256
    assert received.document["package_id"] == descriptor["package_id"]
