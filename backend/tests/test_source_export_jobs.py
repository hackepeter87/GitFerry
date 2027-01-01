from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import gitferry.source_export_jobs as export_jobs
import pytest
from gitferry.application_package import inspect_package
from gitferry.operations import ExecutorBusy, OperationExecutor
from gitferry.package_archive import estimate_package_archive_bytes, receive_package_archive
from gitferry.plan_runner import BackgroundPlanWorker, PlanRunner
from gitferry.runtime import RuntimePaths
from gitferry.source_export_jobs import SourceExportJobs
from gitferry.source_exports import SourceExportConflict
from gitferry.state_migrations import MIGRATIONS, SCHEMA_VERSION
from gitferry.state_store import StateStore
from gitferry.storage_capacity import CapacityReport, CapacityShortfall
from gitferry.transfer_plans import PlanService
from test_source_exports import configure, mock_reads, requested


def jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SourceExportJobs:
    source = configure(tmp_path)
    mock_reads(monkeypatch)
    return SourceExportJobs(source.state, source.paths, source.references)


def test_explicit_queue_uses_immutable_capture_and_archive(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.exports.prepare(requested(), export_id="unrequested")
    assert service.run_next() is None
    assert service.get("unrequested")["status"] == "prepared"
    queued = service.create("requested", requested())
    assert queued["status"] == "queued"
    assert service.create("requested", requested()) == queued
    result = service.run_next()
    assert result and result["status"] == "ready" and result["capture_status"] == "captured"
    assert service.get("unrequested")["capture_status"] == "prepared"
    stream, job = service.open_download("requested")
    with stream:
        raw = stream.read()
    assert len(raw) == job["archive_size"]
    assert hashlib.sha256(raw).hexdigest() == job["archive_sha256"]
    archive = tmp_path / "received.zip"
    archive.write_bytes(raw)
    artifact = receive_package_archive(archive, tmp_path / "received")
    assert artifact.document["recipient"]["instance_key"] == "b"
    assert service.queue("requested")["status"] == "ready"
    assert service.run_next() is None


def test_changed_request_cannot_reuse_export_id(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("stable", requested())
    changed = {**requested(), "include_metadata": False}
    with pytest.raises(SourceExportConflict, match="changed selection"):
        service.create("stable", changed)
    assert service.get("stable")["request"]["include_metadata"] is True


def test_queued_export_can_be_cancelled_idempotently_without_source_access(tmp_path, monkeypatch):
    service = jobs(tmp_path, monkeypatch)
    service.create("stopped", requested())
    stopped = service.cancel("stopped")
    assert stopped["status"] == "cancelled" and stopped["cancel_requested"]
    assert service.cancel("stopped") == stopped
    assert service.create("stopped", requested()) == stopped
    assert service.run_next() is None
    with service.state.read_connection() as connection:
        events = connection.execute("SELECT action FROM source_export_events").fetchall()
    assert [row["action"] for row in events] == ["cancelled"]
    assert service.queue("stopped")["export_id"] == "stopped"
    result = service.run_next()
    assert result["status"] == "ready" and not result["cancel_requested"]


def test_cancel_after_capture_can_resume_without_rereading_source(tmp_path, monkeypatch):
    service = jobs(tmp_path, monkeypatch)
    service.create("reuse-capture", requested())
    capture = service.exports._run_owned

    def request_stop(export_id, **kwargs):
        source = capture(export_id, **kwargs)
        pending = service.cancel(export_id)
        assert pending["status"] == "running" and pending["cancel_requested"]
        assert service.cancel(export_id) == pending
        return source

    with monkeypatch.context() as hook:
        hook.setattr(service.exports, "_run_owned", request_stop)
        stopped = service.run_next()
    assert stopped["status"] == "cancelled" and stopped["capture_status"] == "captured"
    with service.state.read_connection() as connection:
        events = connection.execute("SELECT action FROM source_export_events ORDER BY event_id")
        assert [row["action"] for row in events] == ["cancel_requested", "cancelled"]

    reopened = SourceExportJobs(
        StateStore(service.state.path), service.paths, service.exports.references
    )
    monkeypatch.setattr(
        reopened.exports,
        "_capture",
        lambda *_args: pytest.fail("confirmed work was captured again"),
    )
    reopened.queue("reuse-capture")
    result = reopened.run_next()
    assert result["status"] == "ready"
    assert result["package_digest"] == stopped["package_digest"]
    assert reopened.run_next() is None


def test_in_flight_error_cannot_override_a_cancel_request_or_allow_implicit_resume(
    tmp_path, monkeypatch
) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("failed-while-stopping", requested())

    def interrupted(*_args, **_kwargs):
        assert service.cancel("failed-while-stopping")["cancel_requested"]
        raise OSError("synthetic capture device failure")

    monkeypatch.setattr(service.exports, "_capture", interrupted)
    stopped = service.run_next()
    assert stopped["status"] == "cancelled"
    assert stopped["error_code"] == "export-delivery-not-confirmed"
    assert service.create("failed-while-stopping", requested()) == stopped
    assert service.run_next() is None
    assert service.queue("failed-while-stopping")["status"] == "queued"


def test_cancel_before_publication_claim_removes_staged_archive(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("staged", requested())
    write = export_jobs.write_package_archive

    def cancel_after_write(*args, **kwargs):
        result = write(*args, **kwargs)
        pending = service.cancel("staged")
        assert pending["cancel_requested"] and not pending["publish_started"]
        return result

    monkeypatch.setattr(export_jobs, "write_package_archive", cancel_after_write)
    stopped = service.run_next()
    assert stopped["status"] == "cancelled" and stopped["capture_status"] == "captured"
    assert list(service._directory("staged", create=False).iterdir()) == []


def test_publication_claim_exposes_irreversible_boundary_before_file_publication(
    tmp_path, monkeypatch
) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("publishing", requested())
    publish = export_jobs._publish_file

    def cancel_before_link(source, destination):
        assert not destination.exists()
        current = service.cancel("publishing")
        assert current["publish_started"] and not current["cancel_requested"]
        return publish(source, destination)

    monkeypatch.setattr(export_jobs, "_publish_file", cancel_before_link)
    ready = service.run_next()
    assert ready["status"] == "ready" and not ready["publish_started"]


def test_cancel_during_confirmation_of_prior_archive_keeps_archived_bytes(
    tmp_path, monkeypatch
) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("verify-existing", requested())

    def fail_confirmation():
        raise OSError("synthetic stop after publishing the archive")

    assert service.run_next(after_publish_hook=fail_confirmation)["status"] == "failed"
    archive = service._directory("verify-existing", create=False) / "package.zip"
    saved = archive.read_bytes()
    verify = service._verify_archive_candidate

    def cancel_during_verify(path, expected):
        integrity = verify(path, expected)
        pending = service.cancel("verify-existing")
        assert pending["cancel_requested"] and not pending["publish_started"]
        return integrity

    service.queue("verify-existing")
    with monkeypatch.context() as hook:
        hook.setattr(service, "_verify_archive_candidate", cancel_during_verify)
        assert service.run_next()["status"] == "cancelled"
    assert archive.read_bytes() == saved
    service.queue("verify-existing")
    resumed = service.run_next()
    assert resumed["status"] == "ready"
    assert resumed["archive_sha256"] == hashlib.sha256(saved).hexdigest()


def test_pending_cancellation_survives_process_exit_before_first_capture(tmp_path, monkeypatch):
    service = jobs(tmp_path, monkeypatch)
    service.create("interrupted-export", requested())
    script = """
import os
import sys
from pathlib import Path
from gitferry.runtime import RuntimePaths
from gitferry.source_export_jobs import SourceExportJobs
from gitferry.state_store import StateStore
paths = RuntimePaths(*(Path(value) for value in sys.argv[1:4]))
jobs = SourceExportJobs(StateStore(paths.state_database), paths)
if sys.argv[4] == 'crash':
    def crash_before_capture(export_id, **kwargs):
        with jobs.state.transaction() as connection:
            connection.execute("UPDATE source_exports SET status='capturing' WHERE export_id=?",
                               (export_id,))
        assert jobs.cancel(export_id)['status'] == 'running'
        os._exit(91)
    jobs.exports._run_owned = crash_before_capture
    jobs.run_next()
else:
    def unexpected_capture(*args, **kwargs):
        raise AssertionError('cancelled source work was entered')
    jobs.exports._run_owned = unexpected_capture
    import json
    print(json.dumps(jobs.run_next()))
"""

    def invoke(mode: str):
        paths = RuntimePaths(
            service.state.path, service.paths.package_directory, service.paths.work_directory
        )
        return subprocess.run(  # noqa: S603 -- fixed synthetic restart program
            [
                sys.executable,
                "-c",
                script,
                str(paths.state_database),
                str(paths.package_directory),
                str(paths.work_directory),
                mode,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

    assert invoke("crash").returncode == 91
    assert service.get("interrupted-export")["cancel_requested"]
    assert service.get("interrupted-export")["capture_status"] == "capturing"
    result = invoke("resume")
    assert result.returncode == 0, result.stderr
    recovered = json.loads(result.stdout)
    assert recovered["status"] == "cancelled"
    assert recovered["capture_status"] == "prepared"
    assert not (service.paths.package_directory / "interrupted-export").exists()


def test_recipients_are_local_registrations_without_remote_approval(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    recipients = service.recipients()
    assert {item["instance_key"] for item in recipients} == {"a", "b"}
    assert all(
        set(item) == {"instance_key", "display_name", "installation_marker"} for item in recipients
    )


def test_version_nine_upgrade_preserves_capture_and_does_not_queue_it(tmp_path) -> None:
    database = tmp_path / "old.sqlite3"
    with sqlite3.connect(database) as connection:
        for version in range(1, 10):
            connection.executescript(MIGRATIONS[version])
            connection.execute("INSERT INTO schema_migrations VALUES (?,?)", (version, "synthetic"))
        connection.execute("PRAGMA user_version=9")
        connection.execute(
            "INSERT INTO source_exports VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "existing",
                "a" * 64,
                json.dumps(requested()),
                "{}",
                "captured",
                "b" * 64,
                "b" * 64,
                None,
                "synthetic",
                "synthetic",
            ),
        )
        before = connection.execute("SELECT * FROM source_exports").fetchone()
    state = StateStore(database)
    with state.read_connection() as connection:
        assert tuple(connection.execute("SELECT * FROM source_exports").fetchone()) == before
        assert (
            connection.execute("SELECT count(*) FROM source_export_deliveries").fetchone()[0] == 0
        )
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_version_24_upgrade_preserves_confirmed_signed_delivery(tmp_path) -> None:
    database = tmp_path / "signed.sqlite3"
    with sqlite3.connect(database) as connection:
        for version in range(1, 25):
            connection.executescript(MIGRATIONS[version])
            connection.execute("INSERT INTO schema_migrations VALUES (?,?)", (version, "synthetic"))
        connection.execute("PRAGMA user_version=24")
        connection.execute(
            "INSERT INTO source_exports VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "existing",
                "a" * 64,
                json.dumps(requested()),
                "{}",
                "captured",
                "b" * 64,
                "b" * 64,
                None,
                "synthetic",
                "synthetic",
            ),
        )
        connection.execute(
            "INSERT INTO source_export_deliveries VALUES (?,?,?,?,?,?,?,?,?)",
            ("existing", "ready", "c" * 64, "c" * 64, 15, None, "synthetic", "synthetic", "signer"),
        )
        before = connection.execute("SELECT * FROM source_export_deliveries").fetchone()
    with StateStore(database).read_connection() as connection:
        row = connection.execute("SELECT * FROM source_export_deliveries").fetchone()
        assert tuple(row) == (*before, 0, 0)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("phase", ["staged", "published"])
def test_schema_24_candidate_migrates_past_cancel_barrier_and_recovers(
    tmp_path, monkeypatch, phase: str
) -> None:
    import shutil

    import gitferry.package_archive as archive_module

    current_root = tmp_path / "current"
    current_root.mkdir()
    service = jobs(current_root, monkeypatch)
    export_id = f"migration-{phase}"
    service.create(export_id, requested())
    service.exports.run(export_id)
    package = service.paths.package_directory / export_id
    with service.state.read_connection() as connection:
        capture_row = tuple(
            connection.execute(
                "SELECT * FROM source_exports WHERE export_id=?", (export_id,)
            ).fetchone()
        )

    database = tmp_path / f"schema-24-{phase}.sqlite3"
    package_root = tmp_path / f"packages-{phase}"
    work_root = tmp_path / f"work-{phase}"
    package_root.mkdir()
    work_root.mkdir()
    shutil.copytree(package, package_root / export_id)
    delivery = work_root / ".downloads" / export_id
    delivery.mkdir(parents=True)
    archive_path = delivery / ("package.zip" if phase == "published" else "candidate.zip")
    archive_module.write_package_archive(
        package_root / export_id,
        archive_path,
        artifact=inspect_package(package_root / export_id),
    )
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    size = archive_path.stat().st_size

    with sqlite3.connect(database) as connection:
        for version in range(1, 25):
            connection.executescript(MIGRATIONS[version])
            connection.execute("INSERT INTO schema_migrations VALUES (?,?)", (version, "synthetic"))
        connection.execute("PRAGMA user_version=24")
        connection.execute("INSERT INTO source_exports VALUES (?,?,?,?,?,?,?,?,?,?)", capture_row)
        connection.execute(
            "INSERT INTO source_export_deliveries(export_id,status,candidate_digest,"
            "archive_sha256,archive_size,error_code,created_at,updated_at,signer_key_id) "
            "VALUES (?,'running',?,NULL,?,NULL,?,?,NULL)",
            (export_id, digest, size, capture_row[8], capture_row[9]),
        )

    paths = RuntimePaths(database, package_root, work_root)
    recovered = SourceExportJobs(StateStore(database), paths)
    pending = recovered.cancel(export_id)
    assert pending["status"] == "running"
    assert not pending["cancel_requested"] and pending["publish_started"]

    ready = recovered.run_next()
    assert ready is not None and ready["status"] == "ready"
    assert ready["archive_sha256"] == digest and ready["archive_size"] == size
    with recovered.open_download(export_id)[0] as stream:
        assert hashlib.sha256(stream.read()).hexdigest() == digest


def test_schema_24_unpaired_candidate_does_not_claim_publish_barrier(tmp_path) -> None:
    database = tmp_path / "schema-24-unpaired.sqlite3"
    with sqlite3.connect(database) as connection:
        for version in range(1, 25):
            connection.executescript(MIGRATIONS[version])
            connection.execute("INSERT INTO schema_migrations VALUES (?,?)", (version, "synthetic"))
        connection.execute("PRAGMA user_version=24")
        connection.execute(
            "INSERT INTO source_exports VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "unpaired",
                "a" * 64,
                "{}",
                "{}",
                "captured",
                "b" * 64,
                "c" * 64,
                None,
                "synthetic",
                "synthetic",
            ),
        )
        connection.execute(
            "INSERT INTO source_export_deliveries(export_id,status,candidate_digest,"
            "archive_size,created_at,updated_at) VALUES ('unpaired','running',?,NULL,?,?)",
            ("d" * 64, "synthetic", "synthetic"),
        )

    package_root, work_root = tmp_path / "packages", tmp_path / "work"
    package_root.mkdir()
    work_root.mkdir()
    recovered = SourceExportJobs(
        StateStore(database), RuntimePaths(database, package_root, work_root)
    )
    pending = recovered.cancel("unpaired")
    assert pending["status"] == "running" and pending["cancel_requested"]
    assert not pending["publish_started"]


def test_existing_executor_excludes_export_job(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("exclusive", requested())
    with OperationExecutor(service.state, "another-writer"):
        with pytest.raises(ExecutorBusy):
            service.run_next()
    assert service.get("exclusive")["status"] == "queued"
    assert service.run_next()["status"] == "ready"


def test_failure_is_visible_and_needs_explicit_retry(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("failure", requested())
    with monkeypatch.context() as fault:
        fault.setattr(
            service.exports,
            "_capture",
            lambda *args: (_ for _ in ()).throw(
                RuntimeError("synthetic-private-detail-must-not-leak")
            ),
        )
        result = service.run_next()
    assert result["status"] == "failed"
    assert "synthetic-private" not in json.dumps(result)
    assert service.run_next() is None
    assert service.create("failure", requested())["status"] == "failed"
    assert service.queue("failure")["status"] == "queued"
    assert service.run_next()["status"] == "ready"


def test_outbound_archive_shortfall_retries_confirmed_capture_without_source_access(
    tmp_path, monkeypatch
) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("capacity", requested())
    capture_calls = 0
    original_capture = service.exports._capture

    def capture(*args, **kwargs):
        nonlocal capture_calls
        capture_calls += 1
        return original_capture(*args, **kwargs)

    monkeypatch.setattr(service.exports, "_capture", capture)
    demands = []

    def reject(items, _roots):
        demands.extend(items)
        item = items[0]
        requested_bytes = item.bytes
        return CapacityReport(
            (),
            (
                CapacityShortfall(
                    "volume-1",
                    (f"{item.stage}:{item.label}",),
                    requested_bytes,
                    0,
                    requested_bytes,
                ),
            ),
        )

    service.capacity_check = reject
    failed = service.run_next()
    assert failed is not None
    assert failed["status"] == "failed"
    assert failed["capture_status"] == "captured"
    assert failed["error_code"] == "export-storage-insufficient"
    assert str(tmp_path) not in json.dumps(failed)
    delivery = service.paths.work_directory / ".downloads/capacity"
    assert not (delivery / "candidate.zip").exists()
    assert not (delivery / "package.zip").exists()
    assert not list(delivery.glob(".candidate.zip.*.part"))
    assert capture_calls == 1
    artifact = inspect_package(service.paths.package_directory / "capacity")
    assert len(demands) == 1
    assert demands[0].label == "outbound-package-archive"
    assert demands[0].bytes == estimate_package_archive_bytes(artifact)

    service.capacity_check = lambda _items, _roots: CapacityReport((), ())
    assert service.queue("capacity")["status"] == "queued"
    retried = service.run_next()
    assert retried is not None and retried["status"] == "ready"
    assert retried["capture_status"] == "captured"
    assert capture_calls == 1


def test_archive_estimate_covers_signed_and_unsigned_stored_zip(tmp_path, monkeypatch) -> None:
    import gitferry.package_archive as archive_module
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    service = jobs(tmp_path, monkeypatch)
    service.create("estimate", requested())
    service.exports.run("estimate")
    artifact = inspect_package(service.paths.package_directory / "estimate")
    expected_unsigned = estimate_package_archive_bytes(artifact)
    expected_signed = estimate_package_archive_bytes(artifact, signing=True)

    def unexpected_inspection(_directory):
        raise AssertionError("writer should reuse the supplied inspected inventory")

    monkeypatch.setattr(archive_module, "inspect_package", unexpected_inspection)
    unsigned = tmp_path / "unsigned.zip"
    archive_module.write_package_archive(artifact.directory, unsigned, artifact=artifact)
    key = Ed25519PrivateKey.generate()
    signed = tmp_path / "signed.zip"
    archive_module.write_package_archive(
        artifact.directory, signed, signing_key=key, artifact=artifact
    )

    assert unsigned.stat().st_size <= expected_unsigned
    assert signed.stat().st_size <= expected_signed
    assert expected_signed > expected_unsigned


def test_changed_archive_cannot_be_downloaded(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("tampered", requested())
    service.run_next()
    archive = service.paths.work_directory / ".downloads/tampered/package.zip"
    raw = bytearray(archive.read_bytes())
    raw[-1] ^= 1
    archive.write_bytes(raw)
    with pytest.raises(SourceExportConflict, match="bytes changed"):
        service.open_download("tampered")


def test_unproven_published_archive_is_not_recovered(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("foreign", requested())
    directory = service.paths.work_directory / ".downloads/foreign"
    directory.mkdir(parents=True)
    (directory / "package.zip").write_bytes(b"unproven bytes")
    result = service.run_next()
    assert result["status"] == "failed" and result["archive_sha256"] is None
    assert (directory / "package.zip").read_bytes() == b"unproven bytes"


@pytest.mark.parametrize("phase", ["normal", "before-link", "after-link"])
def test_real_process_restart_recovers_only_confirmed_archive_evidence(
    tmp_path, monkeypatch, phase: str
) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("restart", requested())
    # Capture once. The child must package this immutable capture without source
    # network access or test-harness-injected digests/target identifiers.
    service.exports.run("restart")
    program = """
import os, sys, json
from pathlib import Path
import gitferry.source_export_jobs as export_jobs
from gitferry.runtime import RuntimePaths
from gitferry.source_export_jobs import SourceExportJobs
from gitferry.state_store import StateStore
root=Path(sys.argv[1])
db=root/'state.sqlite3'
service=SourceExportJobs(StateStore(db),RuntimePaths(db,root/'packages',root/'work'))
def offline(*args,**kwargs): raise AssertionError('capture attempted during offline restart')
service.exports._capture=offline
def interrupt(*args): os._exit(91)
if sys.argv[2] == 'before-link':
    export_jobs._publish_file = interrupt
hook=interrupt if sys.argv[2]=='after-link' else None
service.run_next(after_publish_hook=hook)
print(json.dumps(service.get('restart')))
"""
    args = [sys.executable, "-c", program, str(tmp_path)]
    first = subprocess.run(  # noqa: S603
        [*args, phase],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert first.returncode == (0 if phase == "normal" else 91), first.stderr
    if phase != "normal":
        pending = service.cancel("restart")
        assert pending["status"] == "running" and pending["publish_started"]
        assert not pending["cancel_requested"]
    second = subprocess.run(  # noqa: S603
        [*args, "normal"], capture_output=True, text=True, check=True, timeout=20
    )
    result = json.loads(second.stdout)
    assert result["status"] == "ready"
    with service.open_download("restart")[0] as stream:
        assert hashlib.sha256(stream.read()).hexdigest() == result["archive_sha256"]


def test_background_worker_continues_without_browser(tmp_path, monkeypatch) -> None:
    service = jobs(tmp_path, monkeypatch)
    service.create("background", requested())
    completed = threading.Event()

    def run_export():
        result = service.run_next()
        if result:
            completed.set()
        return result

    runner = PlanRunner(
        PlanService(service.state), lambda _: (_ for _ in ()).throw(AssertionError())
    )
    worker = BackgroundPlanWorker(runner, run_export=run_export)
    worker.start()
    try:
        assert completed.wait(10), "background command did not reach a concrete result"
        assert service.get("background")["status"] == "ready"
    finally:
        worker.stop()
    assert not worker.thread.is_alive()


def test_managed_download_requires_signing_evidence_and_recovers_signed_archive(
    tmp_path, monkeypatch
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from gitferry.package_trust import archive_policy
    from gitferry.transport_envelope import key_id
    from gitferry.transport_trust import TransportTrust

    prior = jobs(tmp_path, monkeypatch)
    prior.create("historical", requested())
    historical = prior.run_next()
    assert historical["status"] == "ready" and historical["signer_key_id"] is None
    managed = SourceExportJobs(
        prior.state, prior.paths, prior.exports.references, require_signing=True
    )
    with pytest.raises(SourceExportConflict, match="requires a new signed export"):
        managed.open_download("historical")
    with managed.state.transaction() as connection:
        connection.execute(
            "UPDATE source_export_deliveries SET status='running',archive_sha256=NULL "
            "WHERE export_id='historical'"
        )
    rejected = managed.run_next()
    assert rejected["status"] == "failed"
    assert rejected["error_code"] == "export-signing-unavailable"

    key = Ed25519PrivateKey.generate()
    path = tmp_path / "synthetic.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    monkeypatch.setenv("GITFERRY_SIGNING_KEY_FILE", str(path))
    managed.create("signed-download", requested())

    def interrupt() -> None:
        raise SystemExit(11)

    with pytest.raises(SystemExit):
        managed.run_next(after_publish_hook=interrupt)
    recovered = SourceExportJobs(
        StateStore(prior.state.path), prior.paths, prior.exports.references, require_signing=True
    )
    ready = recovered.run_next()
    assert ready["export_id"] == "signed-download"
    assert ready["status"] == "ready" and ready["signer_key_id"] == key_id(key.public_key())
    incoming = tmp_path / "signed.zip"
    stream, _ = recovered.open_download("signed-download")
    with stream:
        incoming.write_bytes(stream.read())
    recipient = StateStore(tmp_path / "recipient.sqlite3")
    TransportTrust(recipient).trust_signer(key.public_key(), "provision")
    assert (
        receive_package_archive(
            incoming, tmp_path / "signed-received", policy=archive_policy(recipient)
        ).document["recipient"]["instance_key"]
        == "b"
    )
