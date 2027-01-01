from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import gitferry.package_uploads as package_uploads
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from gitferry.api import create_app
from gitferry.auth import AuthService
from gitferry.package_archive import write_package_archive
from gitferry.package_uploads import INCOMING_PART_NAME, PackageUploads, UploadConflict
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
from gitferry.storage_retention import StorageRetention
from gitferry.transport_trust import TransportTrust
from test_package_uploads import receive, setup
from test_signed_application_archive import _fixture


def _two_services(root: Path, data: bytes) -> tuple[PackageUploads, PackageUploads]:
    root.mkdir(mode=0o700)
    work = root / "work"
    packages = root / "packages"
    work.mkdir(mode=0o700)
    packages.mkdir(mode=0o700)
    first_db, second_db = root / "first.sqlite3", root / "second.sqlite3"
    first = PackageUploads(StateStore(first_db), RuntimePaths(first_db, packages, work))
    second = PackageUploads(StateStore(second_db), RuntimePaths(second_db, packages, work))
    return first, second


def _admitted_archive(tmp_path: Path) -> tuple[PackageUploads, Path]:
    source, artifact, uploads = _fixture(tmp_path)
    uploads.paths.work_directory.chmod(0o700)
    uploads.paths.package_directory.chmod(0o700)
    key = Ed25519PrivateKey.generate()
    TransportTrust(uploads.state).trust_signer(key.public_key(), "provision")
    signed = tmp_path / "signed.zip"
    write_package_archive(source, signed, signing_key=key)
    receive(uploads, signed.read_bytes(), "ready-archive")
    state = uploads.state
    state.register_instance("target", "Target", "https://target.invalid", "synthetic-target")
    with state.transaction() as connection:
        connection.execute(
            "INSERT INTO package_receipts VALUES (?,?,?,?,?,?)",
            (
                artifact.document["package_id"],
                artifact.digest_sha256,
                "target",
                "ready-archive",
                json.dumps(artifact.document),
                "2000-01-01T00:00:00+00:00",
            ),
        )
        connection.execute("UPDATE package_uploads SET updated_at='2000-01-01T00:00:00+00:00'")
    return uploads, uploads.paths.work_directory / ".uploads" / "ready-archive" / "archive.zip"


def test_release_only_the_redundant_ready_archive(tmp_path: Path) -> None:
    uploads, archive = _admitted_archive(tmp_path)
    size = archive.stat().st_size
    retention = StorageRetention(uploads)
    initial = uploads.get("ready-archive")
    assert retention.release_ready_archive("ready-archive") == {
        "status": "released",
        "upload_id": "ready-archive",
        "removed_archive_bytes": size,
    }
    assert not archive.exists()
    assert uploads.resume("ready-archive")["package_digest"] == initial["package_digest"]
    assert retention.release_ready_archive("ready-archive")["removed_archive_bytes"] == 0
    assert (uploads.paths.package_directory / "ready-archive" / "metadata/manifest.json").is_file()
    with uploads.state.read_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM package_receipts").fetchone()[0] == 1
        assert (
            connection.execute("SELECT COUNT(*) FROM transport_archive_evidence").fetchone()[0] == 1
        )


def test_archive_release_preserves_a_reviewed_unfinished_plan(tmp_path: Path) -> None:
    uploads, archive = _admitted_archive(tmp_path)
    document = json.dumps({"inventory": {"request": {"package_ref": "ready-archive"}}})
    with uploads.state.transaction() as connection:
        connection.execute(
            "INSERT INTO transfer_plans "
            "(plan_id,digest,target_instance_key,profile_revision,evidence_digest,round_key,"
            "document_json,status,created_at,updated_at) VALUES "
            "('draft',?,'target',1,?,'round',?,'draft','synthetic','synthetic')",
            ("a" * 64, "b" * 64, document),
        )
    assert StorageRetention(uploads).release_ready_archive("ready-archive") == {
        "status": "blocked",
        "reason": "recovery-evidence-protected",
    }
    assert archive.is_file()
    with uploads.state.read_connection() as connection:
        assert not connection.execute("SELECT 1 FROM upload_archive_releases").fetchone()


def test_archive_release_recovers_durable_intent_after_unlink(tmp_path: Path, monkeypatch) -> None:
    uploads, archive = _admitted_archive(tmp_path)
    retention = StorageRetention(uploads)

    def interrupt_directory_sync(_fd):
        raise OSError("synthetic stop after unlink")

    with monkeypatch.context() as fault:
        fault.setattr(os, "fsync", interrupt_directory_sync)
        with pytest.raises(OSError, match="after unlink"):
            retention.release_ready_archive("ready-archive")
    assert not archive.exists()
    with uploads.state.read_connection() as connection:
        assert (
            connection.execute("SELECT released_at FROM upload_archive_releases").fetchone()[0]
            is None
        )
    assert uploads.resume("ready-archive")["status"] == "ready"
    with pytest.raises(UploadConflict, match="released archive"):
        with uploads.receiving("ready-archive", uploads.get("ready-archive")["archive_size"]):
            pytest.fail("a pending release cannot recreate its archived bytes")
    assert retention.release_ready_archive("ready-archive")["status"] == "released"


def test_archive_release_keeps_unexpected_hard_links(tmp_path: Path) -> None:
    uploads, archive = _admitted_archive(tmp_path)
    alias = tmp_path / "outside.zip"
    os.link(archive, alias)
    with pytest.raises(UploadConflict, match="ownership"):
        StorageRetention(uploads).release_ready_archive("ready-archive")
    assert archive.samefile(alias)
    with uploads.state.read_connection() as connection:
        assert not connection.execute("SELECT 1 FROM upload_archive_releases").fetchone()


def test_other_database_cannot_clean_same_id_part(tmp_path: Path) -> None:
    _, data = setup(tmp_path / "source")
    first, second = _two_services(tmp_path / "shared", data)
    context = first.receiving("same-id", len(data))
    sink = context.__enter__()
    sink.write(data[:17])
    part = first.paths.work_directory / ".uploads" / "same-id" / INCOMING_PART_NAME
    original = part.read_bytes()

    with pytest.raises(UploadConflict, match="ownership is unproven"):
        with second.receiving("same-id", len(data)):
            pytest.fail("second database must not adopt the first staging file")
    with second.state.transaction() as connection:
        db_device, db_inode = second._database_identity()
        connection.execute(
            "INSERT INTO package_uploads "
            "(upload_id,archive_size,status,archive_sha256,package_digest,summary_json,"
            "error_code,created_at,updated_at,staging_token,staging_db_device,staging_db_inode) "
            "VALUES ('same-id',?,'receiving',NULL,NULL,NULL,NULL,?,?,?,?,?)",
            (
                len(data),
                "2000-01-01T00:00:00+00:00",
                "2000-01-01T00:00:00+00:00",
                secrets.token_hex(32),
                db_device,
                db_inode,
            ),
        )
    with pytest.raises(UploadConflict, match="belongs to another"):
        with second.receiving("same-id", len(data)):
            pytest.fail("foreign ownership must be rejected before receiving state is refreshed")
    with second.state.read_connection() as connection:
        assert (
            connection.execute(
                "SELECT updated_at FROM package_uploads WHERE upload_id='same-id'"
            ).fetchone()[0]
            == "2000-01-01T00:00:00+00:00"
        )
    report = StorageRetention(second).cleanup_expired_incomplete_uploads()

    assert report["removed"] == []
    assert report["failures"] == [{"upload_id": "same-id", "reason": "ownership-unproven"}]
    assert part.read_bytes() == original
    context.__exit__(RuntimeError, RuntimeError("synthetic disconnect"), None)


def test_copied_database_cannot_authorize_cleanup_of_shared_staging(tmp_path: Path) -> None:
    service, data = setup(tmp_path)
    context = service.receiving("copied-state", len(data))
    sink = context.__enter__()
    sink.write(data[:19])
    part = service.paths.work_directory / ".uploads" / "copied-state" / INCOMING_PART_NAME
    original = part.read_bytes()

    copied_db = tmp_path / "copied-state.sqlite3"
    with service.state.read_connection() as source_connection:
        target_connection = sqlite3.connect(copied_db)
        try:
            source_connection.backup(target_connection)
        finally:
            target_connection.close()
    copied = PackageUploads(
        StateStore(copied_db),
        RuntimePaths(copied_db, service.paths.package_directory, service.paths.work_directory),
    )
    with copied.state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET updated_at='2000-01-01T00:00:00+00:00' "
            "WHERE upload_id='copied-state'"
        )

    result = StorageRetention(copied).cleanup_expired_incomplete_uploads()

    assert result["removed"] == []
    assert result["failures"] == [{"upload_id": "copied-state", "reason": "ownership-unproven"}]
    assert part.read_bytes() == original
    context.__exit__(RuntimeError, RuntimeError("synthetic disconnect"), None)


def _make_stale_owned_part(service: PackageUploads, upload_id: str) -> tuple[Path, Path]:
    context = service.receiving(upload_id, 10)
    sink = context.__enter__()
    sink.write(b"partial")
    context.__exit__(RuntimeError, RuntimeError("synthetic disconnect"), None)
    directory = service.paths.work_directory / ".uploads" / upload_id
    part = directory / INCOMING_PART_NAME
    part.write_bytes(b"partial")
    part.chmod(0o600)
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET status='receiving',archive_sha256=NULL,"
            "package_digest=NULL,summary_json=NULL,updated_at='2000-01-01T00:00:00+00:00' "
            "WHERE upload_id=?",
            (upload_id,),
        )
    return directory, part


def test_symlink_upload_namespace_is_reported_and_left_untouched(tmp_path: Path) -> None:
    service, _ = setup(tmp_path)
    _, part = _make_stale_owned_part(service, "symlinked")
    uploads = service.paths.work_directory / ".uploads"
    moved = service.paths.work_directory / ".uploads-real"
    uploads.rename(moved)
    uploads.symlink_to(moved, target_is_directory=True)

    result = StorageRetention(service).cleanup_expired_incomplete_uploads()

    assert result["removed"] == []
    assert result["failures"] == [{"upload_id": "symlinked", "reason": "cleanup-failed"}]
    assert part.read_bytes() == b"partial"


def test_directory_substitution_after_open_cannot_redirect_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = setup(tmp_path)
    directory, _ = _make_stale_owned_part(service, "substituted")
    moved = directory.with_name("pinned-original")
    decoy = tmp_path / "decoy"
    decoy.mkdir(mode=0o700)
    decoy_part = decoy / INCOMING_PART_NAME
    decoy_part.write_bytes(b"other database part")
    decoy_part.chmod(0o600)
    original_reader = PackageUploads._read_staging_marker_at

    def substitute(cls, directory_fd):
        directory.rename(moved)
        directory.symlink_to(decoy, target_is_directory=True)
        return original_reader(directory_fd)

    monkeypatch.setattr(PackageUploads, "_read_staging_marker_at", classmethod(substitute))

    result = StorageRetention(service).cleanup_expired_incomplete_uploads()

    assert result["removed"] == ["substituted"]
    assert not moved.joinpath(INCOMING_PART_NAME).exists()
    assert decoy_part.read_bytes() == b"other database part"
    assert directory.is_symlink()


@pytest.mark.parametrize(
    "corruption", ["hardlinked-marker", "hardlinked-part", "malformed-token", "confirmed-hash"]
)
def test_unproven_candidate_is_reported_without_aborting_cleanup(
    tmp_path: Path, corruption: str
) -> None:
    service, _ = setup(tmp_path)
    directory, part = _make_stale_owned_part(service, "unproven")
    marker = directory / ".incoming.owner"
    external_link = tmp_path / "marker-link"
    if corruption == "hardlinked-marker":
        os.link(marker, external_link)
    elif corruption == "hardlinked-part":
        os.link(part, external_link)
    else:
        with service.state.transaction() as connection:
            if corruption == "malformed-token":
                connection.execute(
                    "UPDATE package_uploads SET staging_token=? WHERE upload_id='unproven'",
                    ("z" * 64,),
                )
            else:
                connection.execute(
                    "UPDATE package_uploads SET archive_sha256=? WHERE upload_id='unproven'",
                    ("a" * 64,),
                )

    result = StorageRetention(service).cleanup_expired_incomplete_uploads()

    assert result["removed"] == []
    if corruption == "confirmed-hash":
        assert result["protected"] == 1
        assert result["failures"] == []
    else:
        expected_reason = (
            "part-unavailable" if corruption == "hardlinked-part" else "ownership-unproven"
        )
        assert result["failures"] == [{"upload_id": "unproven", "reason": expected_reason}]
    assert part.read_bytes() == b"partial"
    external_link.unlink(missing_ok=True)


@pytest.mark.parametrize("cancelled", [False, True])
def test_crash_left_incomplete_part_expires_without_erasing_cancel_history(
    tmp_path: Path, cancelled: bool
) -> None:
    service, data = setup(tmp_path)
    (tmp_path / "source.zip").write_bytes(data)
    program = """
import os, sys
from pathlib import Path
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
with service.receiving('crash-left',int(sys.argv[2])) as sink:
    sink.write((root/'source.zip').read_bytes()[:23])
    os._exit(91)
"""
    command = [sys.executable, "-c", program, str(tmp_path), str(len(data))]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)  # noqa: S603
    assert result.returncode == 91, result.stderr

    part = tmp_path / "work" / ".uploads" / "crash-left" / INCOMING_PART_NAME
    assert part.exists()
    if cancelled:
        assert service.cancel("crash-left")["error_code"] == "upload-cancelled"
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET updated_at='2000-01-01T00:00:00+00:00' "
            "WHERE upload_id='crash-left'"
        )
    report = StorageRetention(service, incomplete_ttl=timedelta(days=1))
    result = report.cleanup_expired_incomplete_uploads()

    assert result["removed"] == ["crash-left"]
    assert result["failures"] == []
    assert not part.exists()
    receipt = service.get("crash-left")
    assert receipt["status"] == "failed"
    assert receipt["error_code"] == ("upload-cancelled" if cancelled else "upload-staging-expired")
    assert "staging_token" not in receipt
    event = receipt["events"][-1]
    assert (event["action"], event["from_status"], event["to_status"]) == (
        "staging_expired",
        "cancelled" if cancelled else "receiving",
        "cancelled" if cancelled else "failed",
    )
    if cancelled:
        assert receipt["events"][-2]["action"] == "cancel"
        assert receive(service, data, "crash-left")["status"] == "ready"


def test_retry_refreshes_expiry_before_part_and_crash_is_not_immediately_expired(
    tmp_path: Path,
) -> None:
    service, data = setup(tmp_path)
    with service.receiving("retry-crash", len(data)) as sink:
        sink.write(data[:17])
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET updated_at='2000-01-01T00:00:00+00:00' "
            "WHERE upload_id='retry-crash'"
        )
    program = """
import os, sys
from pathlib import Path
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
with service.receiving('retry-crash',int(sys.argv[2])) as sink:
    sink.write((root/'source.zip').read_bytes()[:23])
    os._exit(92)
"""
    (tmp_path / "source.zip").write_bytes(data)
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program, str(tmp_path), str(len(data))],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 92, result.stderr

    refreshed = service.get("retry-crash")
    part = tmp_path / "work" / ".uploads" / "retry-crash" / INCOMING_PART_NAME
    assert refreshed["status"] == "receiving"
    assert refreshed["error_code"] is None
    assert refreshed["updated_at"] > "2000-01-01T00:00:00+00:00"
    assert part.exists()
    assert StorageRetention(service).cleanup_expired_incomplete_uploads()["expired_candidates"] == 0
    assert part.exists()
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET updated_at='2000-01-01T00:00:00+00:00' "
            "WHERE upload_id='retry-crash'"
        )
    assert StorageRetention(service).cleanup_expired_incomplete_uploads()["removed"] == [
        "retry-crash"
    ]


def test_atomic_marker_failure_does_not_refresh_or_publish_partial_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, data = setup(tmp_path)
    with service.receiving("marker-retry", len(data)) as sink:
        sink.write(data[:11])
    directory = service.paths.work_directory / ".uploads" / "marker-retry"
    marker = directory / ".incoming.owner"
    marker.unlink()
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET updated_at='2000-01-01T00:00:00+00:00' "
            "WHERE upload_id='marker-retry'"
        )
    monkeypatch.setattr(
        package_uploads.os,
        "link",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("synthetic marker publish failure")
        ),
    )

    with pytest.raises(OSError, match="synthetic marker publish failure"):
        with service.receiving("marker-retry", len(data)):
            pytest.fail("body must not be accepted before atomic marker publication")

    assert service.get("marker-retry")["status"] == "failed"
    assert service.get("marker-retry")["updated_at"] == "2000-01-01T00:00:00+00:00"
    assert not marker.exists()
    assert not (directory / INCOMING_PART_NAME).exists()


def test_marker_link_crash_window_recovers_only_reserved_same_inode_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, data = setup(tmp_path)
    original_unlink = os.unlink

    def interrupt_after_link(path, *args, **kwargs):
        if (
            isinstance(path, str)
            and path.startswith(".incoming.owner.")
            and path.endswith(".pending")
        ):
            raise OSError("synthetic interruption after marker link")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(package_uploads.os, "unlink", interrupt_after_link)
    with pytest.raises(OSError, match="synthetic interruption"):
        with service.receiving("marker-link-retry", len(data)):
            pytest.fail("body must wait for marker publication recovery")
    monkeypatch.setattr(package_uploads.os, "unlink", original_unlink)

    directory = service.paths.work_directory / ".uploads" / "marker-link-retry"
    with service.state.read_connection() as connection:
        token = connection.execute(
            "SELECT staging_token FROM package_uploads WHERE upload_id='marker-link-retry'"
        ).fetchone()[0]
    marker = directory / ".incoming.owner"
    pending = directory / f".incoming.owner.{token}.pending"
    assert marker.stat().st_nlink == 2
    assert pending.stat().st_nlink == 2

    assert receive(service, data, "marker-link-retry")["status"] == "ready"
    assert marker.stat().st_nlink == 1
    assert not pending.exists()


def test_arbitrary_marker_hardlink_is_not_recovered_as_pending_alias(tmp_path: Path) -> None:
    service, data = setup(tmp_path)
    with service.receiving("arbitrary-marker-link", len(data)) as sink:
        sink.write(data[:9])
    marker = service.paths.work_directory / ".uploads" / "arbitrary-marker-link" / ".incoming.owner"
    external_link = tmp_path / "not-reserved-pending"
    os.link(marker, external_link)

    with pytest.raises(UploadConflict, match="ownership is unproven"):
        with service.receiving("arbitrary-marker-link", len(data)):
            pytest.fail("arbitrary marker hardlinks must not be adopted")
    assert marker.stat().st_nlink == 2
    external_link.unlink()


def test_v22_unproven_part_is_preserved_while_same_id_retry_uses_owned_candidate(
    tmp_path: Path,
) -> None:
    service, data = setup(tmp_path)
    upload_id = "legacy-retry"
    timestamp = "2000-01-01T00:00:00+00:00"
    with service.state.transaction() as connection:
        connection.execute(
            "INSERT INTO package_uploads "
            "(upload_id,archive_size,status,archive_sha256,package_digest,summary_json,"
            "error_code,created_at,updated_at,staging_token,staging_db_device,staging_db_inode) "
            "VALUES (?,?,'receiving',NULL,NULL,NULL,NULL,?,?,NULL,NULL,NULL)",
            (upload_id, len(data), timestamp, timestamp),
        )
    legacy_directory = service.paths.work_directory / ".uploads" / upload_id
    legacy_directory.mkdir(mode=0o700, parents=True)
    old_part = legacy_directory / "incoming.part"
    old_part.write_bytes(b"unproven old part")
    old_part.chmod(0o600)

    result = receive(service, data, upload_id)

    assert result["status"] == "ready"
    assert old_part.read_bytes() == b"unproven old part"
    assert not (legacy_directory / INCOMING_PART_NAME).exists()


def test_resume_uses_legacy_part_only_when_saved_hash_proves_it(tmp_path: Path) -> None:
    service, data = setup(tmp_path)
    upload_id = "legacy-proof"
    digest = hashlib.sha256(data).hexdigest()
    timestamp = "2000-01-01T00:00:00+00:00"
    with service.state.transaction() as connection:
        connection.execute(
            "INSERT INTO package_uploads "
            "(upload_id,archive_size,status,archive_sha256,package_digest,summary_json,"
            "error_code,created_at,updated_at,staging_token,staging_db_device,staging_db_inode) "
            "VALUES (?,?,'validating',?,NULL,NULL,NULL,?,?,NULL,NULL,NULL)",
            (upload_id, len(data), digest, timestamp, timestamp),
        )
    directory = service.paths.work_directory / ".uploads" / upload_id
    directory.mkdir(mode=0o700, parents=True)
    legacy_part = directory / "incoming.part"
    legacy_part.write_bytes(data)
    legacy_part.chmod(0o600)

    result = service.resume(upload_id)

    assert result["status"] == "ready"
    assert (directory / "archive.zip").exists()
    assert not legacy_part.exists()


def test_cleanup_api_requires_admin_csrf(tmp_path: Path) -> None:
    service, _ = setup(tmp_path)
    auth = AuthService(service.state)
    auth.bootstrap_admin("synthetic.admin", "synthetic retention password")
    application = create_app(auth_service=auth)
    application.state.package_uploads = service
    client = TestClient(application, base_url="https://testserver")
    path = "/api/v1/storage/retention/cleanup"

    assert client.post(path).status_code == 401
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "synthetic.admin", "password": "synthetic retention password"},
    )
    assert login.status_code == 200
    assert client.post(path).status_code == 403
    response = client.post(
        path,
        headers={"x-gitferry-csrf": client.cookies["gitferry_csrf"]},
    )
    assert response.status_code == 200
    assert response.json() == {
        "expired_candidates": 0,
        "removed": [],
        "protected": 0,
        "failures": [],
    }


def test_release_api_requires_admin_csrf_and_preserves_receipt(tmp_path: Path) -> None:
    service, archive = _admitted_archive(tmp_path)
    auth = AuthService(service.state)
    auth.bootstrap_admin("synthetic.admin", "synthetic retention password")
    application = create_app(auth_service=auth)
    application.state.package_uploads = service
    client = TestClient(application, base_url="https://testserver")
    url = "/api/v1/storage/retention/release/ready-archive"
    assert client.post(url, json={}).status_code == 401
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "synthetic.admin", "password": "synthetic retention password"},
    )
    assert response.status_code == 200
    assert client.post(url, json={}).status_code == 403
    assert archive.is_file()
    headers = {"x-gitferry-csrf": client.cookies["gitferry_csrf"]}
    assert client.post(url, json={"unexpected": True}, headers=headers).status_code == 400
    assert archive.is_file()
    response = client.post(url, json={}, headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "released"
    assert not archive.exists()
    assert service.get("ready-archive")["status"] == "ready"


@pytest.mark.parametrize("valid_prefix", [True, False])
def test_retry_distinguishes_partial_pending_marker_from_unproven_bytes(
    tmp_path: Path, valid_prefix: bool
) -> None:
    service, data = setup(tmp_path)
    with service.receiving("incomplete-marker", len(data)):
        pass
    directory = service.paths.work_directory / ".uploads" / "incomplete-marker"
    marker = directory / ".incoming.owner"
    complete = marker.read_bytes()
    marker.unlink()
    token = complete.decode().splitlines()[-1]
    pending = directory / f".incoming.owner.{token}.pending"
    partial = complete[:12] if valid_prefix else b"unrelated"
    pending.write_bytes(partial)
    pending.chmod(0o600)
    if not valid_prefix:
        with pytest.raises(UploadConflict, match="ownership is unproven"):
            with service.receiving("incomplete-marker", len(data)):
                pytest.fail("unproven marker cannot authorize an upload")
        assert pending.read_bytes() == partial
        assert not marker.exists()
        return
    with service.receiving("incomplete-marker", len(data)) as sink:
        sink.write(data)
        assert sink.finish()["status"] == "ready"
    assert marker.read_bytes() == complete
    assert not pending.exists()
