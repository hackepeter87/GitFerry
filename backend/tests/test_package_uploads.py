from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from gitferry.api import create_app
from gitferry.application_package import PackageError, write_package
from gitferry.auth import AuthService
from gitferry.operations import ExecutorBusy, OperationExecutor
from gitferry.package_archive import write_package_archive
from gitferry.package_uploads import (
    PackageUploads,
    UploadCancelled,
    UploadConflict,
    UploadLimit,
)
from gitferry.runtime import RuntimeContext, RuntimePaths
from gitferry.state_store import StateStore
from gitferry.storage_capacity import (
    CapacityReport,
    CapacityShortfall,
    CapacityShortfallError,
    preflight_capacity,
)
from test_application_package import with_metadata


def setup(tmp_path: Path, *, limit: int = 1024**2) -> tuple[PackageUploads, bytes]:
    source = tmp_path / "source"
    document, _ = with_metadata(source, 2)
    write_package(source, document)
    archive = tmp_path / "source.zip"
    write_package_archive(source, archive)
    paths = RuntimePaths(tmp_path / "state.sqlite3", tmp_path / "packages", tmp_path / "work")
    paths.package_directory.mkdir()
    paths.work_directory.mkdir()
    paths.package_directory.chmod(0o700)
    paths.work_directory.chmod(0o700)
    return PackageUploads(
        StateStore(paths.state_database), paths, max_bytes=limit
    ), archive.read_bytes()


def receive(service: PackageUploads, data: bytes, identifier: str = "upload-test") -> dict:
    with service.receiving(identifier, len(data)) as sink:
        for position in range(0, len(data), 31):
            sink.write(data[position : position + 31])
        return sink.finish()


def counts(service: PackageUploads) -> dict[str, int]:
    with service.state.read_connection() as connection:
        return {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in (
                "instances",
                "realms",
                "identity_bindings",
                "object_origins",
                "object_mappings",
                "baselines",
                "operations",
                "package_receipts",
            )
        }


def test_files_only_receipt_and_identical_replay_grant_no_authority(tmp_path) -> None:
    service, data = setup(tmp_path)
    before = counts(service)
    result = receive(service, data)
    assert result["status"] == "ready" and result["package_ref"] == "upload-test"
    assert result["archive_sha256"] == hashlib.sha256(data).hexdigest()
    assert result["summary"]["inventory_complete"] is False
    assert result["summary"]["metadata_present"] is True
    destination = service.paths.package_directory / "upload-test"
    assert (destination / "metadata/manifest.json").read_bytes() == (
        tmp_path / "source/metadata/manifest.json"
    ).read_bytes()
    assert receive(service, data)["package_digest"] == result["package_digest"]
    assert service.resume("upload-test")["package_digest"] == result["package_digest"]
    assert len(service.list()) == 1
    assert counts(service) == before == dict.fromkeys(before, 0)


def test_upload_history_records_only_lifecycle_transitions_on_detail(tmp_path) -> None:
    service, data = setup(tmp_path)
    result = receive(service, data)

    events = result["events"]
    assert [(event["action"], event["from_status"], event["to_status"]) for event in events] == [
        ("created", None, "failed"),
        ("receiving", "failed", "receiving"),
        ("validating", "receiving", "validating"),
        ("ready", "validating", "ready"),
    ]
    assert all(event["occurred_at"] for event in events)
    assert "events" not in service.list()[0]
    assert all(
        set(event) == {"event_id", "action", "from_status", "to_status", "occurred_at"}
        for event in events
    )


def test_upload_history_distinguishes_cancel_retry_and_worker_failure(tmp_path) -> None:
    service, data = setup(tmp_path)
    with pytest.raises(UploadCancelled):
        with service.receiving("history-cancel", len(data)) as sink:
            sink.write(data[:7])
            service.cancel("history-cancel")
            sink.write(data[7:])

    retry = receive(service, data, "history-cancel")
    cancel_events = [event for event in retry["events"] if event["action"] == "cancel"]
    assert len(cancel_events) == 1
    assert cancel_events[0]["to_status"] == "cancelled"
    assert ("retry", "cancelled", "failed") in [
        (event["action"], event["from_status"], event["to_status"]) for event in retry["events"]
    ]

    invalid_id = "history-worker-failure"
    with pytest.raises(PackageError):
        with service.receiving(invalid_id, 3) as sink:
            sink.write(b"bad")
            sink.finish()
    failed_events = service.get(invalid_id)["events"]
    assert [(event["action"], event["to_status"]) for event in failed_events][-1] == (
        "failure",
        "failed",
    )


def test_conflicting_repetition_cannot_replace_confirmed_bytes(tmp_path) -> None:
    service, data = setup(tmp_path)
    original = receive(service, data)
    changed = data[:-1] + bytes([data[-1] ^ 1])
    with pytest.raises(UploadConflict, match="different bytes"):
        receive(service, changed)
    with pytest.raises(UploadConflict, match="different declared size"):
        receive(service, data + b"extra")
    assert service.get("upload-test") == original
    assert not list(service.paths.work_directory.rglob("incoming.owned.part"))


def test_cancel_during_body_is_durable_and_incomplete_upload_can_restart(tmp_path) -> None:
    service, data = setup(tmp_path)
    with pytest.raises(UploadCancelled):
        with service.receiving("cancel-body", len(data)) as sink:
            sink.write(data[:7])
            cancelled = service.cancel("cancel-body")
            assert cancelled["error_code"] == "upload-cancelled"
            sink.write(data[7:])
    receipt = service.get("cancel-body")
    assert receipt["status"] == "failed"
    assert receipt["error_code"] == "upload-cancelled"
    assert receipt["archive_sha256"] is None
    assert not any(event["action"] == "retry_failed" for event in receipt["events"])
    assert receive(service, data, "cancel-body")["status"] == "ready"


@pytest.mark.parametrize("retry_cancelled", [False, True])
def test_cancel_after_marker_creation_wins_over_prepared_upload(
    tmp_path, monkeypatch, retry_cancelled
) -> None:
    service, data = setup(tmp_path)
    if retry_cancelled:
        with service.receiving("cancel-setup", len(data)) as sink:
            sink.write(data[:7])
            service.cancel("cancel-setup")
    ensure = service._ensure_staging_token

    def cancel_after_marker(directory, token, device, inode):
        ensure(directory, token, device, inode)
        service.cancel("cancel-setup")

    monkeypatch.setattr(service, "_ensure_staging_token", cancel_after_marker)
    with pytest.raises(UploadCancelled):
        with service.receiving("cancel-setup", len(data)) as sink:
            sink.write(data)
    receipt = service.get("cancel-setup")
    assert receipt["status"] == "failed"
    assert receipt["error_code"] == "upload-cancelled"
    assert receipt["archive_sha256"] is None


def test_invalid_staging_marker_keeps_prior_cancellation(tmp_path, monkeypatch) -> None:
    service, data = setup(tmp_path)
    with service.receiving("cancel-marker", len(data)) as sink:
        sink.write(data[:7])
        service.cancel("cancel-marker")
    previous = service.get("cancel-marker")

    def reject_marker(*_args):
        raise UploadConflict("synthetic unsafe staging marker")

    monkeypatch.setattr(service, "_ensure_staging_token", reject_marker)
    with pytest.raises(UploadConflict, match="unsafe staging marker"):
        with service.receiving("cancel-marker", len(data)):
            pytest.fail("body must wait for verified staging")
    current = service.get("cancel-marker")
    assert {key: value for key, value in current.items() if key != "events"} == {
        key: value for key, value in previous.items() if key != "events"
    }
    assert current["events"][:-2] == previous["events"]
    assert [event["action"] for event in current["events"][-2:]] == [
        "retry",
        "retry_failed",
    ]
    assert (current["events"][-1]["from_status"], current["events"][-1]["to_status"]) == (
        "failed",
        "cancelled",
    )


def test_cancel_after_archive_preserves_confirmed_bytes_and_resume_reuses_them(tmp_path) -> None:
    service, data = setup(tmp_path)
    archive_path = service._directory("cancel-validation") / "archive.zip"
    with service.receiving("cancel-validation", len(data)) as sink:
        sink.write(data)
        with pytest.raises(UploadCancelled):
            sink.finish(after_archive_hook=lambda: service.cancel("cancel-validation"))
    cancelled = service.get("cancel-validation")
    digest = hashlib.sha256(data).hexdigest()
    assert cancelled["status"] == "failed"
    assert cancelled["error_code"] == "upload-cancelled"
    assert cancelled["archive_sha256"] == digest
    assert archive_path.read_bytes() == data
    with pytest.raises(UploadConflict, match="resume validation"):
        receive(service, data, "cancel-validation")
    resumed = service.resume("cancel-validation")
    assert resumed["status"] == "ready"
    assert resumed["archive_sha256"] == digest
    assert archive_path.read_bytes() == data
    resume_event = resumed["events"][-2]
    assert (resume_event["action"], resume_event["from_status"], resume_event["to_status"]) == (
        "resume",
        "cancelled",
        "validating",
    )


def test_failed_archive_retry_is_visible_and_can_be_cancelled(tmp_path) -> None:
    service, data = setup(tmp_path)
    upload_id = "failed-validation-retry"

    def fail_verification() -> None:
        raise OSError("synthetic verification interruption")

    with pytest.raises(OSError, match="verification interruption"):
        with service.receiving(upload_id, len(data)) as sink:
            sink.write(data)
            sink.finish(after_publish_hook=fail_verification)
    receipt = service.get(upload_id)
    assert receipt["status"] == "failed"
    assert receipt["archive_sha256"] == hashlib.sha256(data).hexdigest()

    def cancel_during_retry() -> None:
        active = service.get(upload_id)
        assert active["status"] == "validating"
        event = active["events"][-1]
        assert (event["action"], event["from_status"], event["to_status"]) == (
            "resume",
            "failed",
            "validating",
        )
        service.cancel(upload_id)

    with pytest.raises(UploadCancelled):
        service.resume(upload_id, after_publish_hook=cancel_during_retry)
    assert service.get(upload_id)["error_code"] == "upload-cancelled"
    completed = service.resume(upload_id)
    assert completed["status"] == "ready"
    assert completed["archive_sha256"] == receipt["archive_sha256"]


def test_cancel_after_digest_receipt_resumes_from_confirmed_staging_candidate(tmp_path) -> None:
    service, data = setup(tmp_path)
    directory = service._directory("cancel-before-publish")
    staging = directory / "incoming.owned.part"
    with service.receiving("cancel-before-publish", len(data)) as sink:
        sink.write(data)
        with pytest.raises(UploadCancelled):
            sink.finish(after_receipt_hook=lambda: service.cancel("cancel-before-publish"))
    cancelled = service.get("cancel-before-publish")
    digest = hashlib.sha256(data).hexdigest()
    assert cancelled["error_code"] == "upload-cancelled"
    assert cancelled["archive_sha256"] == digest
    assert staging.read_bytes() == data
    assert not (directory / "archive.zip").exists()
    resumed = service.resume("cancel-before-publish")
    assert resumed["status"] == "ready"
    assert (directory / "archive.zip").read_bytes() == data


@pytest.mark.parametrize("fault", ["too-large", "truncated", "exception", "invalid-zip"])
def test_incomplete_and_invalid_uploads_publish_no_package(tmp_path, fault) -> None:
    service, data = setup(tmp_path)
    with pytest.raises((UploadLimit, UploadConflict, PackageError, RuntimeError)):
        with service.receiving("broken", len(data)) as sink:
            if fault == "too-large":
                sink.write(data + b"extra")
            elif fault == "truncated":
                sink.write(data[:5])
                sink.finish()
            elif fault == "exception":
                sink.write(data[:5])
                raise RuntimeError("synthetic disconnect")
            else:
                sink.write(b"x" * len(data))
                sink.finish()
    assert service.get("broken")["status"] == "failed"
    assert not (service.paths.package_directory / "broken").exists()
    assert not list(service.paths.work_directory.rglob("incoming.owned.part"))
    assert all(value == 0 for value in counts(service).values())


def test_size_limit_and_active_executor_reject_before_creating_intent(tmp_path) -> None:
    service, data = setup(tmp_path, limit=32)
    with pytest.raises(UploadLimit):
        receive(service, data)
    assert service.list() == []
    service.max_bytes = len(data)
    with OperationExecutor(service.state, "another-executor"), pytest.raises(ExecutorBusy):
        receive(service, data)
    assert service.list() == []


def test_existing_unproven_package_is_not_adopted(tmp_path) -> None:
    service, data = setup(tmp_path)
    destination = service.paths.package_directory / "upload-test"
    destination.mkdir()
    (destination / "keep").write_text("unrelated")
    with pytest.raises(UploadConflict, match="unproven"):
        receive(service, data)
    assert (destination / "keep").read_text() == "unrelated"
    assert service.get("upload-test")["status"] == "failed"


@pytest.mark.parametrize("phase", ["archive", "package"])
def test_actual_process_crash_replays_only_persisted_local_file_evidence(tmp_path, phase) -> None:
    service, data = setup(tmp_path)
    program = """
import json, os, sys
from pathlib import Path
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
if sys.argv[2]=='resume':
    print(json.dumps(service.resume('crash')))
else:
    data=(root/'source.zip').read_bytes()
    with service.receiving('crash',len(data)) as sink:
        sink.write(data)
        hook=lambda: os._exit(91)
        phase='after_archive_hook' if sys.argv[2]=='archive' else 'after_publish_hook'
        sink.finish(**{phase:hook})
"""
    command = [sys.executable, "-c", program, str(tmp_path)]
    first = subprocess.run([*command, phase], capture_output=True, text=True, timeout=20)  # noqa: S603
    assert first.returncode == 91, first.stderr
    assert service.get("crash")["status"] == "validating"
    second = subprocess.run([*command, "resume"], capture_output=True, text=True, timeout=20)  # noqa: S603
    assert second.returncode == 0, second.stderr
    result = json.loads(second.stdout)
    assert result["status"] == "ready"
    assert result["archive_sha256"] == hashlib.sha256(data).hexdigest()
    assert all(value == 0 for value in counts(service).values())


@pytest.mark.parametrize("boundary", ["before-link", "after-link"])
def test_confirmed_upload_recovers_across_archive_link_boundaries(tmp_path, boundary) -> None:
    service, data = setup(tmp_path)
    program = """
import os, sys
from pathlib import Path
from gitferry import package_archive, package_uploads
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
data=(root/'source.zip').read_bytes()
if sys.argv[2]=='before-link':
    package_uploads._publish_file=lambda *_args: os._exit(92)
else:
    link=os.link
    def crash_after_link(source,destination,*args,**kwargs):
        result=link(source,destination,*args,**kwargs)
        if Path(destination).name=='archive.zip': os._exit(93)
        return result
    package_archive.os.link=crash_after_link
with service.receiving('boundary',len(data)) as sink:
    sink.write(data)
    sink.finish()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program, str(tmp_path), boundary],
        capture_output=True,
        text=True,
        timeout=20,
    )  # noqa: S603
    assert result.returncode == (92 if boundary == "before-link" else 93), result.stderr
    if boundary == "before-link":
        # An identical retry must preserve and recover the DB-confirmed staging bytes.
        assert receive(service, data, "boundary")["status"] == "ready"
    else:
        assert service.resume("boundary")["status"] == "ready"
    assert (service.paths.work_directory / ".uploads/boundary/archive.zip").read_bytes() == data


def test_resume_refuses_archive_alias_with_unexpected_link_count(tmp_path) -> None:
    service, data = setup(tmp_path)
    program = """
import os, sys
from pathlib import Path
from gitferry import package_archive
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
link=os.link
def crash_after_link(source,destination,*args,**kwargs):
    result=link(source,destination,*args,**kwargs)
    if Path(destination).name=='archive.zip': os._exit(94)
    return result
package_archive.os.link=crash_after_link
data=(root/'source.zip').read_bytes()
with service.receiving('bad-alias',len(data)) as sink:
    sink.write(data)
    sink.finish()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=20,
    )  # noqa: S603
    assert result.returncode == 94, result.stderr
    directory = service.paths.work_directory / ".uploads/bad-alias"
    archive = directory / "archive.zip"
    staging = directory / "incoming.owned.part"
    extra = directory / "unexpected-alias"
    os.link(staging, extra)
    with pytest.raises(UploadConflict, match="ownership is unproven"):
        service.resume("bad-alias")
    assert staging.exists() and archive.exists() and extra.exists()


def test_released_ready_archive_resumes_from_exact_published_package(tmp_path) -> None:
    service, data = setup(tmp_path)
    result = receive(service, data, "released")
    with service.state.transaction() as connection:
        connection.execute(
            "INSERT INTO upload_archive_releases "
            "(upload_id,archive_sha256,requested_at,released_at) VALUES (?,?,?,?)",
            ("released", result["archive_sha256"], "requested", None),
        )
    archive = service.paths.work_directory / ".uploads/released/archive.zip"
    archive.unlink()

    assert service.resume("released")["package_digest"] == result["package_digest"]
    with pytest.raises(UploadConflict, match="released archive"):
        receive(service, data, "released")

    package_file = service.paths.package_directory / "released/package.json"
    package_file.write_bytes(package_file.read_bytes() + b" ")
    with pytest.raises(UploadConflict, match="published package changed"):
        service.resume("released")


def _crash_during_extraction(service: PackageUploads, data: bytes, root: Path) -> None:
    program = """
import os, sys
from pathlib import Path
from gitferry import package_archive
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
package_archive._extract_member=lambda *_args: os._exit(95)
data=(root/'source.zip').read_bytes()
with service.receiving('orphan',len(data)) as sink:
    sink.write(data)
    sink.finish()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program, str(root)],
        capture_output=True,
        text=True,
        timeout=20,
    )  # noqa: S603
    assert result.returncode == 95, result.stderr


def test_process_orphaned_extraction_is_recovered_under_enrolled_parent(tmp_path) -> None:
    service, data = setup(tmp_path)
    _crash_during_extraction(service, data, tmp_path)
    parents = list(service.paths.package_directory.glob(".gitferry-extract-orphan-*"))
    assert len(parents) == 1
    assert [item.name for item in parents[0].iterdir()] != [".owner"]

    assert service.resume("orphan")["status"] == "ready"
    assert not parents[0].exists()
    assert (service.paths.package_directory / "orphan" / "package.json").is_file()


def test_unexpected_extraction_parent_symlink_is_preserved_and_rejected(tmp_path) -> None:
    service, data = setup(tmp_path)
    _crash_during_extraction(service, data, tmp_path)
    parent = next(service.paths.package_directory.glob(".gitferry-extract-orphan-*"))
    outside = tmp_path / "outside-staging-target"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_text("synthetic")
    escaped = parent / ".orphan.unexpected"
    escaped.symlink_to(outside, target_is_directory=True)

    with pytest.raises(UploadConflict, match="unexpected package extraction staging entry"):
        service.resume("orphan")
    assert escaped.is_symlink() and sentinel.read_text() == "synthetic"
    assert any(item.name.startswith(".orphan.") for item in parent.iterdir())


def _crash_before_extraction_marker(root: Path, phase: str) -> None:
    program = """
import os, sys
from pathlib import Path
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); phase=sys.argv[2]; db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
def crash(self, upload_id):
    with self.state.read_connection() as connection:
        row=connection.execute(
            'SELECT staging_token,staging_db_device,staging_db_inode '
            'FROM package_uploads WHERE upload_id=?', (upload_id,)
        ).fetchone()
    token=row['staging_token']; device=row['staging_db_device']; inode=row['staging_db_inode']
    parent=self.paths.package_directory/f'.gitferry-extract-{upload_id}-{token}'
    parent.mkdir(mode=0o700)
    if phase=='partial':
        pending=parent/f'.owner.{token}.pending'
        with pending.open('wb') as stream:
            stream.write(bytes.fromhex('67697466657272792d75706c6f61642d76310a'))
            stream.flush()
            os.fsync(stream.fileno())
        pending.chmod(0o600)
    elif phase=='foreign':
        payload=parent/'unrelated'
        payload.mkdir()
        (payload/'keep').write_text('synthetic')
    os._exit(96)
PackageUploads._prepare_extraction_parent=crash
data=(root/'source.zip').read_bytes()
with service.receiving('orphan',len(data)) as sink:
    sink.write(data)
    sink.finish()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program, str(root), phase],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 96, result.stderr


def test_empty_extraction_parent_after_crash_is_enrolled_on_retry(tmp_path) -> None:
    service, _data = setup(tmp_path)
    _crash_before_extraction_marker(tmp_path, "empty")
    parent = next(service.paths.package_directory.glob(".gitferry-extract-orphan-*"))
    assert list(parent.iterdir()) == []

    assert service.resume("orphan")["status"] == "ready"
    assert not parent.exists()
    assert (service.paths.package_directory / "orphan" / "package.json").is_file()


def test_partial_token_bound_extraction_marker_is_restarted(tmp_path) -> None:
    service, _data = setup(tmp_path)
    _crash_before_extraction_marker(tmp_path, "partial")
    parent = next(service.paths.package_directory.glob(".gitferry-extract-orphan-*"))
    pending = next(parent.glob(".owner.*.pending"))
    assert pending.read_bytes().startswith(b"gitferry-upload-v1")

    assert service.resume("orphan")["status"] == "ready"
    assert not parent.exists()
    assert (service.paths.package_directory / "orphan" / "package.json").is_file()


def test_foreign_extraction_parent_child_is_preserved_and_rejected(tmp_path) -> None:
    service, _data = setup(tmp_path)
    _crash_before_extraction_marker(tmp_path, "foreign")
    parent = next(service.paths.package_directory.glob(".gitferry-extract-orphan-*"))
    sentinel = parent / "unrelated/keep"

    with pytest.raises(UploadConflict, match="unmarked package extraction parent is not empty"):
        service.resume("orphan")
    assert sentinel.read_text() == "synthetic"


def test_mount_guard_refusal_preserves_stale_extraction_child(tmp_path, monkeypatch) -> None:
    from gitferry import package_uploads
    from gitferry.runtime import RuntimeStorageError

    service, data = setup(tmp_path)
    _crash_during_extraction(service, data, tmp_path)
    parent = next(service.paths.package_directory.glob(".gitferry-extract-orphan-*"))
    child = next(path for path in parent.iterdir() if path.name.startswith(".orphan."))
    visited = []

    def reject_mount(path):
        visited.append(path)
        raise RuntimeStorageError("synthetic mounted subtree")

    monkeypatch.setattr(package_uploads, "refuse_mounted_subtree", reject_mount)
    with pytest.raises(RuntimeStorageError, match="mounted subtree"):
        service.resume("orphan")
    assert visited == [child]
    assert child.is_dir()


@pytest.mark.parametrize("phase", ["before", "during", "after"])
def test_trusted_proof_crash_recovers_owned_staging_and_keeps_unowned_evidence(
    tmp_path, phase
) -> None:
    from gitferry.package_trust import TransportTrust

    service, data = setup(tmp_path)
    receive(service, data, "proof-recheck")
    archive_digest = hashlib.sha256(data).hexdigest()
    TransportTrust(service.state).approve_legacy(archive_digest, "provision")
    upload_directory = service.paths.work_directory / ".uploads/proof-recheck"
    unowned = upload_directory / "archive-proof-unowned"
    unowned.mkdir()
    unowned_sentinel = unowned / "keep"
    unowned_sentinel.write_text("synthetic proof evidence")

    program = """
import os, sys
from pathlib import Path
from gitferry import package_archive, package_uploads
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); phase=sys.argv[2]; db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'),require_trust=True)
if phase=='before':
    prepare=PackageUploads._prepare_extraction_parent
    def crash_after_prepare(self,upload_id,**kwargs):
        value=prepare(self,upload_id,**kwargs)
        if kwargs.get('purpose')=='proof': os._exit(97)
        return value
    PackageUploads._prepare_extraction_parent=crash_after_prepare
elif phase=='during':
    package_archive._extract_member=lambda *_args: os._exit(97)
else:
    receive=package_uploads.receive_package_archive
    def crash_after_receive(*args,**kwargs):
        receive(*args,**kwargs)
        os._exit(97)
    package_uploads.receive_package_archive=crash_after_receive
service.resume('proof-recheck')
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program, str(tmp_path), phase],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 97, result.stderr

    proof_parents = list(upload_directory.glob(".gitferry-proof-proof-recheck-*"))
    assert len(proof_parents) == 1
    service.require_trust = True
    result = service.resume("proof-recheck")
    assert result["status"] == "ready"
    assert result["summary"]["transport_trust"]["status"] == "legacy"
    assert [item.name for item in proof_parents[0].iterdir()] == [".owner"]
    assert unowned_sentinel.read_text() == "synthetic proof evidence"


def test_historical_unenrolled_receipt_recovers_proof_without_claiming_old_paths(
    tmp_path,
) -> None:
    from gitferry.package_trust import TransportTrust

    service, data = setup(tmp_path)
    receive(service, data, "historical-proof")
    archive_digest = hashlib.sha256(data).hexdigest()
    TransportTrust(service.state).approve_legacy(archive_digest, "provision")
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET staging_token=NULL,staging_db_device=NULL,"
            "staging_db_inode=NULL WHERE upload_id=?",
            ("historical-proof",),
        )
    upload_directory = service.paths.work_directory / ".uploads/historical-proof"
    legacy_temp = upload_directory / "archive-proof-legacy"
    legacy_temp.mkdir()
    legacy_sentinel = legacy_temp / "keep"
    legacy_sentinel.write_text("unowned historical evidence")
    legacy_part = upload_directory / "archive-proof.part"
    legacy_part.write_bytes(b"unowned")

    program = """
import os, sys
from pathlib import Path
from gitferry import package_archive
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths
from gitferry.state_store import StateStore
root=Path(sys.argv[1]); db=root/'state.sqlite3'
service=PackageUploads(StateStore(db),RuntimePaths(db,root/'packages',root/'work'),require_trust=True)
package_archive._extract_member=lambda *_args: os._exit(98)
service.resume('historical-proof')
"""
    crashed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert crashed.returncode == 98, crashed.stderr
    proof_parent = next(upload_directory.glob(".gitferry-proof-historical-proof-*"))

    service.require_trust = True
    result = service.resume("historical-proof")
    assert result["status"] == "ready"
    assert result["summary"]["transport_trust"]["status"] == "legacy"
    assert [item.name for item in proof_parent.iterdir()] == [".owner"]
    assert legacy_sentinel.read_text() == "unowned historical evidence"
    assert legacy_part.read_bytes() == b"unowned"
    with service.state.read_connection() as connection:
        receipt = connection.execute(
            "SELECT staging_token,staging_db_device,staging_db_inode "
            "FROM package_uploads WHERE upload_id=?",
            ("historical-proof",),
        ).fetchone()
    assert tuple(receipt) == (None, None, None)


def api(tmp_path: Path) -> tuple[TestClient, PackageUploads, bytes, dict[str, str]]:
    service, data = setup(tmp_path)
    auth = AuthService(service.state)
    auth.bootstrap_admin("synthetic.admin", "synthetic upload password")
    application = create_app(auth_service=auth)
    application.state.package_uploads = service
    client = TestClient(application, base_url="https://testserver")
    response = client.post(
        "/api/v1/auth/login",
        json={
            "username": "synthetic.admin",
            "password": "synthetic upload password",
        },
    )
    assert response.status_code == 200
    return (
        client,
        service,
        data,
        {
            "content-type": "application/zip",
            "x-gitferry-archive-size": str(len(data)),
            "x-gitferry-csrf": client.cookies["gitferry_csrf"],
        },
    )


def test_protected_api_upload_resume_and_saved_summary(tmp_path) -> None:
    client, service, data, headers = api(tmp_path)
    route = "/api/v1/package-uploads/upload-http"
    assert (
        client.put(
            route,
            content=data,
            headers={k: v for k, v in headers.items() if k != "x-gitferry-csrf"},
        ).status_code
        == 403
    )
    assert service.list() == []
    uploaded = client.put(route, content=data, headers=headers)
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["status"] == "ready"
    detail = client.get(route).json()
    assert detail["summary"]["metadata_present"]
    assert detail["events"][-1]["action"] == "ready"
    assert "events" not in client.get("/api/v1/package-uploads").json()[0]
    assert len(client.get("/api/v1/package-uploads").json()) == 1
    response = client.post(
        route + "/resume", json={}, headers={"x-gitferry-csrf": headers["x-gitferry-csrf"]}
    )
    assert response.status_code == 200
    assert response.json()["package_digest"] == uploaded.json()["package_digest"]
    assert [event["action"] for event in client.get(route).json()["events"]] == [
        "created",
        "receiving",
        "validating",
        "ready",
    ]
    client.cookies.clear()
    assert client.get(route).status_code == 401
    assert client.put(route, content=data, headers=headers).status_code == 401


def test_http_size_and_content_type_are_checked_before_writes(tmp_path) -> None:
    client, service, data, headers = api(tmp_path)
    route = "/api/v1/package-uploads/invalid"
    assert (
        client.put(
            route, content=data, headers={**headers, "content-type": "text/plain"}
        ).status_code
        == 415
    )
    assert (
        client.put(
            route, content=data, headers={**headers, "x-gitferry-archive-size": "1"}
        ).status_code
        == 400
    )
    assert (
        client.put(
            route, content=data, headers={**headers, "x-gitferry-archive-size": "NaN"}
        ).status_code
        == 400
    )
    assert service.list() == []


def test_extraction_enospc_is_storage_error_and_archive_remains_resumable(
    tmp_path, monkeypatch
) -> None:
    import errno

    from gitferry import package_archive

    client, service, data, headers = api(tmp_path)
    original = package_archive._extract_member

    def no_space(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "synthetic no space")

    monkeypatch.setattr(package_archive, "_extract_member", no_space)
    response = client.put("/api/v1/package-uploads/enospc", content=data, headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "storage_unavailable"
    receipt = service.get("enospc")
    assert receipt["status"] == "failed"
    assert receipt["archive_sha256"] == hashlib.sha256(data).hexdigest()
    assert (service.paths.work_directory / ".uploads/enospc/archive.zip").read_bytes() == data

    monkeypatch.setattr(package_archive, "_extract_member", original)
    assert service.resume("enospc")["status"] == "ready"


def test_cancel_api_requires_admin_csrf_and_same_id_can_restart(tmp_path) -> None:
    client, service, data, headers = api(tmp_path)
    route = "/api/v1/package-uploads/upload-cancel-http"
    with service.receiving("upload-cancel-http", len(data)) as sink:
        sink.write(data[:5])
    anonymous = TestClient(client.app, base_url="https://testserver")
    assert anonymous.post(route + "/cancel", json={}).status_code == 401
    assert client.post(route + "/cancel", json={}).status_code == 403
    cancelled = client.post(
        route + "/cancel", json={}, headers={"x-gitferry-csrf": headers["x-gitferry-csrf"]}
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["error_code"] == "upload-cancelled"
    restarted = client.put(route, content=data, headers=headers)
    assert restarted.status_code == 200, restarted.text
    assert restarted.json()["upload_id"] == "upload-cancel-http"
    assert restarted.json()["status"] == "ready"


def test_cancel_api_stops_a_stalled_request_body(tmp_path) -> None:
    import asyncio

    import httpx

    client, service, data, headers = api(tmp_path)
    body_started = asyncio.Event()

    async def stalled_body():
        yield data[:5]
        body_started.set()
        await asyncio.Event().wait()

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app),
            base_url="https://testserver",
            cookies=client.cookies,
        ) as asynchronous:
            upload = asyncio.create_task(
                asynchronous.put(
                    "/api/v1/package-uploads/upload-stalled-cancel",
                    content=stalled_body(),
                    headers=headers,
                )
            )
            await asyncio.wait_for(body_started.wait(), timeout=2)
            cancelled = await asynchronous.post(
                "/api/v1/package-uploads/upload-stalled-cancel/cancel",
                json={},
                headers={"x-gitferry-csrf": headers["x-gitferry-csrf"]},
            )
            assert cancelled.status_code == 200, cancelled.text
            return await asyncio.wait_for(upload, timeout=2)

    response = asyncio.run(run())
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "upload_cancelled"
    assert service.get("upload-stalled-cancel")["error_code"] == "upload-cancelled"


def test_receive_timeout_releases_executor_and_preserves_failed_receipt(tmp_path, monkeypatch):
    import asyncio

    import httpx

    client, service, data, headers = api(tmp_path)
    monkeypatch.setenv("GITFERRY_UPLOAD_TIMEOUT_SECONDS", "0.02")

    async def stalled_body():
        yield data[:5]
        await asyncio.Event().wait()

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app),
            base_url="https://testserver",
            cookies=client.cookies,
        ) as asynchronous:
            return await asynchronous.put(
                "/api/v1/package-uploads/stalled", content=stalled_body(), headers=headers
            )

    response = asyncio.run(run())
    assert response.status_code == 408
    assert service.get("stalled")["status"] == "failed"
    assert not list(service.paths.work_directory.rglob("incoming.owned.part"))
    assert not (service.paths.package_directory / "stalled").exists()
    with OperationExecutor(service.state, "after-timeout"):
        assert all(value == 0 for value in counts(service).values())


def test_api_capacity_shortfall_is_507_before_request_body_is_read(tmp_path) -> None:
    import asyncio

    import httpx

    client, service, data, headers = api(tmp_path)
    observed_demands = []
    upload_directory = service.paths.work_directory / ".uploads" / "capacity-blocked"
    upload_directory.mkdir(mode=0o700, parents=True)

    def reject(demands, _roots):
        observed_demands.extend(demands)
        labels = tuple(f"{item.stage}:{item.label}" for item in demands)
        requested = sum(item.bytes for item in demands) + 10
        return CapacityReport(
            (),
            (CapacityShortfall("volume-1", labels, requested, 2, requested - 2),),
        )

    service.capacity_check = reject
    body_started = False

    async def body():
        nonlocal body_started
        body_started = True
        yield data

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app),
            base_url="https://testserver",
            cookies=client.cookies,
        ) as asynchronous:
            return await asynchronous.put(
                "/api/v1/package-uploads/capacity-blocked", content=body(), headers=headers
            )

    response = asyncio.run(run())
    assert response.status_code == 507
    message = response.json()["error"]["message"]
    assert "work:incoming-archive" in message
    assert "requested" in message and "available 2 bytes" in message
    assert "shortfall" in message and str(tmp_path) not in message
    assert not body_started
    assert [item.label for item in observed_demands] == [
        "incoming-archive",
        "package-expansion",
    ]
    assert observed_demands[0].path == upload_directory
    assert list(upload_directory.iterdir()) == []
    assert service.list() == []
    with OperationExecutor(service.state, "after-capacity-reject"):
        pass


def test_actual_extraction_growth_is_rechecked_and_replay_does_not_double_count(
    tmp_path,
) -> None:
    service, data = setup(tmp_path)
    calls = []

    def allow(demands, _roots):
        calls.append(tuple(demands))
        return CapacityReport((), ())

    service.capacity_check = allow
    original = receive(service, data)
    assert [item.label for item in calls[0]] == [
        "incoming-archive",
        "package-expansion",
    ]
    assert [item.label for item in calls[1]] == ["package-expansion"]

    calls.clear()
    assert receive(service, data)["package_digest"] == original["package_digest"]
    assert len(calls) == 1
    assert [(item.stage, item.label) for item in calls[0]] == [("work", "incoming-archive")]


def test_extraction_recheck_shortfall_fails_without_publishing_or_stale_writer_lease(
    tmp_path,
) -> None:
    service, data = setup(tmp_path)
    calls = 0

    def allow_then_reject(demands, _roots):
        nonlocal calls
        calls += 1
        if calls == 1:
            return CapacityReport((), ())
        labels = tuple(f"{item.stage}:{item.label}" for item in demands)
        requested = sum(item.bytes for item in demands) + 10
        return CapacityReport(
            (),
            (CapacityShortfall("volume-1", labels, requested, 0, requested),),
        )

    service.capacity_check = allow_then_reject
    with pytest.raises(CapacityShortfallError):
        receive(service, data, "growth-blocked")
    assert calls == 2
    assert service.get("growth-blocked")["status"] == "failed"
    assert not (service.paths.package_directory / "growth-blocked").exists()
    with OperationExecutor(service.state, "after-growth-reject"):
        pass


def test_trusted_legacy_revalidation_uses_work_growth_without_recharging_package(
    tmp_path,
) -> None:
    from gitferry.package_trust import TransportTrust

    service, data = setup(tmp_path)
    calls = []

    def allow(demands, _roots):
        calls.append(tuple(demands))
        return CapacityReport((), ())

    service.capacity_check = allow
    original = receive(service, data, "legacy-revalidated")
    service.require_trust = True
    TransportTrust(service.state).approve_legacy(hashlib.sha256(data).hexdigest(), "provision")
    calls.clear()

    result = receive(service, data, "legacy-revalidated")

    assert result["package_digest"] == original["package_digest"]
    assert [item.label for item in calls[0]] == [
        "incoming-archive",
        "archive-proof-expansion",
    ]
    assert [(item.stage, item.label) for item in calls[1]] == [("work", "archive-proof-expansion")]
    assert calls[1][0].inodes > 0
    assert calls[1][0].bytes > len(data)
    assert result["summary"]["transport_trust"]["status"] == "legacy"


def test_managed_preflight_rechecks_package_growth_with_real_capacity_math(tmp_path) -> None:
    service, data = setup(tmp_path)
    service.capacity_check = preflight_capacity
    result = receive(service, data, "managed-preflight")
    assert result["status"] == "ready"


def test_extraction_recheck_counts_allocated_file_and_directory_inodes(tmp_path) -> None:
    service, data = setup(tmp_path)
    exact = []

    def allow(demands, _roots):
        exact.extend(demands)
        return CapacityReport((), ())

    service.capacity_check = allow
    receive(service, data, "allocation-check")
    expansion = [d for d in exact if d.label == "package-expansion"][-1]
    assert expansion.bytes > len(data)
    assert expansion.inodes > 1


def test_inode_shortfall_stops_extraction_before_package_creation(tmp_path, monkeypatch) -> None:
    from gitferry import package_archive

    service, data = setup(tmp_path)
    calls = []

    def reject_extraction(demands, _roots):
        calls.append(tuple(demands))
        if any(d.label == "package-expansion" and d.inodes for d in demands):
            requested = sum(d.bytes for d in demands) + 10
            labels = tuple(f"{d.stage}:{d.label}" for d in demands)
            return CapacityReport(
                (),
                (
                    CapacityShortfall(
                        "volume-1",
                        labels,
                        requested,
                        0,
                        requested,
                        requested_inodes=demands[0].inodes,
                        available_inodes=0,
                        shortfall_inodes=demands[0].inodes,
                    ),
                ),
            )
        return CapacityReport((), ())

    service.capacity_check = reject_extraction
    with monkeypatch.context() as blocked:
        blocked.setattr(
            package_archive,
            "_extract_member",
            lambda *_args: pytest.fail("extraction began before capacity was available"),
        )
        with pytest.raises(CapacityShortfallError):
            receive(service, data, "inode-blocked")
    assert any(d.label == "package-expansion" and d.inodes > 0 for d in calls[-1])
    assert not (service.paths.package_directory / "inode-blocked").exists()
    service.capacity_check = lambda _demands, _roots: CapacityReport((), ())
    assert service.resume("inode-blocked")["status"] == "ready"


def test_managed_application_enables_capacity_preflight_by_default(tmp_path, monkeypatch) -> None:
    import gitferry.api

    service, _data = setup(tmp_path)
    monkeypatch.setenv("GITFERRY_RUNTIME_MANAGED", "1")
    monkeypatch.setattr(
        gitferry.api,
        "initialize_runtime",
        lambda: RuntimeContext(service.paths, service.state),
    )
    application = create_app(auth_service=AuthService(service.state))

    with TestClient(application):
        managed_uploads = application.state.package_uploads
        assert managed_uploads.capacity_check is preflight_capacity


def test_resume_rechecks_remaining_package_growth_before_extraction(tmp_path) -> None:
    import shutil

    service, data = setup(tmp_path)
    receive(service, data, "resume-capacity")
    destination = service.paths.package_directory / "resume-capacity"
    shutil.rmtree(destination)
    observed_demands = []

    def reject(demands, _roots):
        observed_demands.extend(demands)
        requested = sum(item.bytes for item in demands) + 10
        labels = tuple(f"{item.stage}:{item.label}" for item in demands)
        return CapacityReport(
            (),
            (CapacityShortfall("volume-1", labels, requested, 0, requested),),
        )

    service.capacity_check = reject
    with pytest.raises(CapacityShortfallError):
        service.resume("resume-capacity")
    assert [(item.stage, item.label) for item in observed_demands] == [
        ("package", "package-expansion")
    ]
    assert not destination.exists()
    with OperationExecutor(service.state, "after-resume-capacity-reject"):
        pass
