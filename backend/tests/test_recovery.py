from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from gitferry import recovery
from gitferry.application_package import PackageError
from gitferry.operations import ExecutorBusy, OperationBlocked, OperationExecutor
from gitferry.package_archive import write_package_archive
from gitferry.package_uploads import PackageUploads
from gitferry.recovery import RecoveryError, create_backup, restore_backup
from gitferry.recovery_hold import restore_is_held
from gitferry.runtime import RuntimePaths, RuntimeStorageError, initialize_runtime
from gitferry.state_migrations import SCHEMA_VERSION
from gitferry.state_store import OriginKey, StateStore, TargetConfirmation, _apply_migrations
from gitferry.storage_retention import StorageRetention
from gitferry.transport_trust import TransportTrust
from test_signed_application_archive import _upload
from test_state_store import register_instances


def _paths(root: Path) -> RuntimePaths:
    return RuntimePaths(root / "state/gitferry.sqlite3", root / "packages", root / "work")


def _qualified_state(tmp_path: Path):
    paths = _paths(tmp_path / "live")
    state = initialize_runtime(paths).store
    register_instances(state)
    state.register_realm("realm-a", "Directory A", "forest-a")
    binding = state.confirm_identity_binding(
        binding_id="explicit-sam",
        source_realm_key="realm-a",
        source_login="sam",
        source_external_id="S-1-5-21-A-1001",
        source_ou_path="OU=People,DC=a,DC=invalid",
        target_instance_key="instance-b",
        target_account_id=41,
        target_login="sam-target",
        mapping_version=1,
    )
    origin = state.register_origin(OriginKey("instance-a", "org/repo", "issue", "17", 3))
    state.create_transfer_round("transfer-1", "instance-a", "instance-b", "org/repo#17")
    state.create_baseline(
        baseline_id="original",
        transfer_round_id="transfer-1",
        origin_id=origin.id,
        ruleset_name="gitea-issue-selected-fields",
        ruleset_version=1,
        baseline={"title": "Original"},
        desired={"title": "Reviewed"},
        observed={"title": "Original"},
        origin_created_at="2026-11-20T10:00:00Z",
        target_native_created_at="2026-11-20T10:05:00Z",
    )
    operation = {
        "origin_id": origin.id,
        "target_instance_key": "instance-b",
        "target_repository_scope": "org/repo",
        "mapping_version": 1,
    }
    state.prepare_operation(
        **operation,
        operation_id="confirmed",
        operation_type="create_issue",
        baseline_id=None,
        intent={"title": "Original"},
    )
    state.prepare_operation(
        **operation,
        operation_id="uncertain",
        operation_type="update_issue",
        baseline_id="original",
        intent={"title": "Reviewed"},
    )
    with OperationExecutor(state, "synthetic") as executor:
        confirmed = executor.execute("confirmed", lambda _: TargetConfirmation("71", 8))
        with pytest.raises(OperationBlocked, match="outcome is unknown"):
            executor.execute("uncertain", _lose_response)
    return paths, state, binding, confirmed


def _lose_response(_intent):
    raise RuntimeError("synthetic lost response")


def _domain_rows(state: StateStore) -> dict:
    with state.read_connection() as connection:
        return {
            name: [tuple(row) for row in connection.execute(query)]
            for name, query in (
                ("origins", "SELECT * FROM object_origins ORDER BY origin_id"),
                ("replicas", "SELECT * FROM object_mappings ORDER BY origin_id"),
                ("baseline", "SELECT * FROM baselines ORDER BY baseline_id"),
                ("events", "SELECT * FROM operation_events ORDER BY event_id"),
                ("conflicts", "SELECT * FROM conflicts ORDER BY conflict_id"),
            )
        }


def test_wal_snapshot_restores_domain_state_and_halts_unknown_replay(tmp_path: Path) -> None:
    paths, live, binding, confirmed = _qualified_state(tmp_path)
    evidence = _domain_rows(live)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "example-token").write_bytes(b"outside-backup-synthetic-secret")
    snapshot, restored = tmp_path / "snapshot", tmp_path / "restored"
    with live.read_connection() as keep_wal:
        keep_wal.execute("BEGIN")
        keep_wal.execute("SELECT 1 FROM realms").fetchall()
        live.register_realm("wal-realm", "Committed from WAL", "wal-commit")
        assert paths.state_database.with_name("gitferry.sqlite3-wal").stat().st_size > 0
        result = create_backup(paths, snapshot)
    assert result["operation_counts"] == {"confirmed": 1, "outcome_unknown": 1}
    assert sorted(p.name for p in (snapshot / "state").iterdir()) == ["gitferry.sqlite3"]
    assert (
        b"outside-backup-synthetic-secret" not in (snapshot / "state/gitferry.sqlite3").read_bytes()
    )
    report = restore_backup(snapshot, restored)
    assert report["activation_required"] and report["backup_id"] == result["backup_id"]
    target = _paths(restored)
    assert restore_is_held(target.state_database)
    state = initialize_runtime(target).store
    assert state.get_realm("wal-realm").external_marker == "wal-commit"
    assert state.get_identity_binding("explicit-sam") == binding
    assert state.get_operation("confirmed") == confirmed
    assert _domain_rows(state) == evidence
    with OperationExecutor(state, "restored-replay") as executor:
        assert executor.execute("confirmed", lambda _: pytest.fail("repeated write")) == confirmed
        with pytest.raises(OperationBlocked, match="unknown outcome"):
            executor.execute("uncertain", lambda _: pytest.fail("ambiguous write repeated"))
    with pytest.raises(RecoveryError, match="destination exists"):
        restore_backup(snapshot, restored)
    assert _domain_rows(state) == evidence


def test_signed_package_and_redundant_zip_are_restored_with_local_ownership(tmp_path: Path) -> None:
    from gitferry.application_package import write_package
    from test_application_package import with_metadata

    paths = _paths(tmp_path / "live")
    state = initialize_runtime(paths).store
    register_instances(state)
    source = tmp_path / "source"
    descriptor, _ = with_metadata(source, 2)
    artifact = write_package(source, descriptor)
    archive = tmp_path / "signed.zip"
    signer = Ed25519PrivateKey.generate()
    TransportTrust(state).trust_signer(signer.public_key(), "provision")
    write_package_archive(source, archive, signing_key=signer)
    receipt = _upload(PackageUploads(state, paths, require_trust=True), archive, "managed")
    with state.transaction() as connection:
        connection.execute(
            "INSERT INTO package_receipts VALUES (?,?,?,?,?,?)",
            (
                artifact.document["package_id"],
                artifact.digest_sha256,
                "instance-b",
                "managed",
                json.dumps(artifact.document),
                "2000-01-01T00:00:00Z",
            ),
        )
        connection.execute("UPDATE package_uploads SET updated_at='2000-01-01T00:00:00Z'")
    (paths.work_directory / "unregistered-secret").write_text("synthetic-unregistered-work")
    snapshot = tmp_path / "snapshot"
    create_backup(paths, snapshot)
    assert not (snapshot / "work/unregistered-secret").exists()
    assert not list(snapshot.rglob("*.owner"))
    restored = _paths(tmp_path / "restored")
    restore_backup(snapshot, restored.state_database.parent.parent)
    restored_state = initialize_runtime(restored).store
    uploads = PackageUploads(restored_state, restored, require_trust=True)
    ownership = uploads._read_staging_token(
        restored.work_directory / ".uploads/managed/.incoming.owner"
    )
    assert ownership and ownership[1:] == uploads._database_identity()
    assert uploads.resume("managed")["package_digest"] == receipt["package_digest"]
    from gitferry.recovery_hold import activate_restored_runtime

    assert _upload(uploads, archive, "additional-verified")["status"] == "ready"
    activate_restored_runtime(restored.state_database)
    assert not restore_is_held(restored.state_database)
    with restored_state.transaction() as connection:
        connection.execute("UPDATE package_uploads SET updated_at='2000-01-01T00:00:00Z'")
    assert StorageRetention(uploads).release_ready_archive("managed")["status"] == "released"
    released_backup = tmp_path / "released-snapshot"
    create_backup(restored, released_backup)
    fresh = tmp_path / "released-restore"
    restore_backup(released_backup, fresh)
    fresh_paths = _paths(fresh)
    assert (
        PackageUploads(
            initialize_runtime(fresh_paths).store, fresh_paths, require_trust=True
        ).resume("managed")["status"]
        == "ready"
    )


def _rewrite_manifest(snapshot: Path, transform) -> None:
    path = snapshot / "backup.json"
    document = json.loads(path.read_bytes())
    transform(document)
    raw = json.dumps(document).encode()
    path.write_bytes(raw)
    (snapshot / "backup.json.sha256").write_text(hashlib.sha256(raw).hexdigest() + "\n")


@pytest.mark.parametrize(
    "fault",
    [
        "digest",
        "changed",
        "missing",
        "extra",
        "symlink",
        "hardlink",
        "traversal",
        "future",
        "newer-app",
        "duplicate",
        "occupied",
        "no-space",
    ],
)
def test_corrupt_or_unsafe_backup_never_publishes_restored_state(tmp_path, monkeypatch, fault):
    paths = _paths(tmp_path / "live")
    initialize_runtime(paths)
    snapshot, output = tmp_path / "snapshot", tmp_path / "output"
    create_backup(paths, snapshot)
    database = snapshot / "state/gitferry.sqlite3"
    if fault == "digest":
        (snapshot / "backup.json.sha256").write_text("bad")
    elif fault == "changed":
        with database.open("r+b") as stream:
            stream.write(b"tamper")
    elif fault == "missing":
        database.unlink()
    elif fault == "extra":
        (snapshot / "work/extra").write_text("unexpected")
    elif fault == "symlink":
        database.unlink()
        database.symlink_to(paths.state_database)
    elif fault == "hardlink":
        os.link(database, tmp_path / "foreign")
    elif fault == "traversal":
        _rewrite_manifest(
            snapshot, lambda doc: doc["files"].update({"packages/safe/../escape": [0, "0" * 64]})
        )
    elif fault == "future":
        _rewrite_manifest(snapshot, lambda doc: doc.update(database_schema=SCHEMA_VERSION + 1))
    elif fault == "newer-app":
        _rewrite_manifest(snapshot, lambda doc: doc.update(gitferry_version="9.0.0"))
    elif fault == "duplicate":
        path = snapshot / "backup.json"
        raw = path.read_bytes().strip()[:-1] + b', "version": 1}'
        path.write_bytes(raw)
        (snapshot / "backup.json.sha256").write_text(hashlib.sha256(raw).hexdigest() + "\n")
    elif fault == "occupied":
        output.mkdir()
        (output / "keep").write_text("pre-existing")
    else:

        def no_space(_path, _required):
            raise RecoveryError("no space")

        monkeypatch.setattr(recovery, "_check_capacity", no_space)
    with pytest.raises((RecoveryError, RuntimeStorageError, PackageError)):
        restore_backup(snapshot, output)
    if fault == "occupied":
        assert (output / "keep").read_text() == "pre-existing"
    else:
        assert not output.exists()
    assert not list(tmp_path.glob(".gitferry-recovery-*"))


@pytest.mark.parametrize("version", list(range(1, SCHEMA_VERSION)))
def test_backup_upgrades_clone_from_each_supported_schema(tmp_path: Path, version: int) -> None:
    paths = _paths(tmp_path / "live")
    for directory in (paths.state_database.parent, paths.package_directory, paths.work_directory):
        directory.mkdir(mode=0o700, parents=True)
    with closing(sqlite3.connect(paths.state_database, isolation_level=None)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        _apply_migrations(connection, 0, version)
    paths.state_database.chmod(0o600)
    snapshot = tmp_path / "snapshot"
    assert create_backup(paths, snapshot)["source_schema"] == version
    with closing(sqlite3.connect(paths.state_database)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == version
    output = tmp_path / "restored"
    assert restore_backup(snapshot, output)["database_schema"] == SCHEMA_VERSION
    assert initialize_runtime(_paths(output)).store.connection_settings()["foreign_keys"] == 1


def test_backup_refuses_active_executor_and_keeps_previous_backup(tmp_path: Path) -> None:
    paths = _paths(tmp_path / "live")
    live = initialize_runtime(paths).store
    saved = tmp_path / "saved"
    create_backup(paths, saved)
    original = (saved / "backup.json").read_bytes()
    with OperationExecutor(live, "active"):
        with pytest.raises(ExecutorBusy):
            create_backup(paths, tmp_path / "new")
    assert not (tmp_path / "new").exists()
    assert (saved / "backup.json").read_bytes() == original


def test_self_consistent_manifest_cannot_replace_known_database_schema(tmp_path: Path) -> None:
    paths = _paths(tmp_path / "live")
    initialize_runtime(paths)
    backup, output = tmp_path / "snapshot", tmp_path / "output"
    create_backup(paths, backup)
    database = backup / "state/gitferry.sqlite3"
    with closing(sqlite3.connect(database, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE sqliteextension (item TEXT)")
    contents = database.read_bytes()
    _rewrite_manifest(
        backup,
        lambda manifest: manifest["files"].update(
            {"state/gitferry.sqlite3": [len(contents), hashlib.sha256(contents).hexdigest()]}
        ),
    )
    with pytest.raises(RecoveryError, match="supported schema"):
        restore_backup(backup, output)
    assert not output.exists()


def test_failed_clone_migration_leaves_original_database_and_backup_name_unused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gitferry.state_migrations import MIGRATIONS

    paths = _paths(tmp_path / "live")
    for directory in (paths.state_database.parent, paths.package_directory, paths.work_directory):
        directory.mkdir(mode=0o700, parents=True)
    with closing(sqlite3.connect(paths.state_database, isolation_level=None)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        _apply_migrations(connection, 0, SCHEMA_VERSION - 2)
    original = paths.state_database.read_bytes()
    destination = tmp_path / "snapshot"
    monkeypatch.setitem(MIGRATIONS, SCHEMA_VERSION, "CREATE INVALID SQL;")
    with pytest.raises(sqlite3.DatabaseError):
        create_backup(paths, destination)
    assert not destination.exists()
    assert paths.state_database.read_bytes() == original
    assert not list(tmp_path.glob(".gitferry-recovery-*"))


def test_backup_keeps_owned_archive_after_link_publication_interrupt(tmp_path: Path) -> None:
    from gitferry.application_package import write_package
    from gitferry.package_uploads import INCOMING_PART_NAME
    from test_application_package import with_metadata

    paths = _paths(tmp_path / "live")
    runtime = initialize_runtime(paths)
    source = tmp_path / "source"
    descriptor, _ = with_metadata(source, 2)
    write_package(source, descriptor)
    archive = tmp_path / "legacy.zip"
    write_package_archive(source, archive)
    data = archive.read_bytes()
    uploads = PackageUploads(runtime.store, paths)
    upload_dir = paths.work_directory / ".uploads/interrupted"
    staged, published = upload_dir / INCOMING_PART_NAME, upload_dir / "archive.zip"

    def interrupted_publication() -> None:
        os.link(staged, published)
        raise OSError("synthetic stop after publishing the archive link")

    with pytest.raises(OSError, match="after publishing"):
        with uploads.receiving("interrupted", len(data)) as sink:
            sink.write(data)
            sink.finish(after_receipt_hook=interrupted_publication)
    assert staged.samefile(published)
    backup = tmp_path / "backup"
    create_backup(paths, backup)
    restored = tmp_path / "restored"
    restore_backup(backup, restored)
    new_paths = _paths(restored)
    target = new_paths.work_directory / ".uploads/interrupted/archive.zip"
    assert target.read_bytes() == data and target.stat().st_nlink == 1
    assert not (target.parent / INCOMING_PART_NAME).exists()
    assert (
        PackageUploads(initialize_runtime(new_paths).store, new_paths).resume("interrupted")[
            "status"
        ]
        == "ready"
    )
    assert staged.samefile(published)


def test_published_export_zip_is_preserved_and_required_until_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gitferry.application_package import write_package
    from test_application_package import with_metadata

    paths = _paths(tmp_path / "live")
    runtime = initialize_runtime(paths)
    source = paths.package_directory / "failed-export"
    descriptor, _ = with_metadata(source, 2)
    artifact = write_package(source, descriptor)
    archive = paths.work_directory / ".downloads/failed-export/package.zip"
    archive.parent.mkdir(parents=True, mode=0o700)
    write_package_archive(source, archive)
    raw = archive.read_bytes()
    with runtime.store.transaction() as connection:
        connection.execute(
            "INSERT INTO source_exports "
            "(export_id,request_hash,request_json,source_identity_json,status,package_digest,"
            "created_at,updated_at) VALUES ('failed-export','synthetic','{}','{}','captured',?,"
            "'2026-01-01','2026-01-01')",
            (artifact.digest_sha256,),
        )
        connection.execute(
            "INSERT INTO source_export_deliveries "
            "(export_id,status,candidate_digest,archive_size,created_at,updated_at) "
            "VALUES ('failed-export','failed',?,?,'2026-01-01','2026-01-01')",
            (hashlib.sha256(raw).hexdigest(), len(raw)),
        )
    backup = tmp_path / "backup"
    create_backup(paths, backup)
    restore_backup(backup, tmp_path / "restored")
    from gitferry.recovery_hold import RestoreHoldError, activate_restored_runtime

    restored = _paths(tmp_path / "restored")
    receipt = restored.work_directory / ".downloads/failed-export/package.zip"
    assert receipt.read_bytes() == raw
    receipt.unlink()
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(restored.package_directory))
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(restored.work_directory))
    monkeypatch.delenv("GITFERRY_DATA_MOUNT", raising=False)
    with pytest.raises(RestoreHoldError, match="validation failed"):
        activate_restored_runtime(restored.state_database)
    assert restore_is_held(restored.state_database)
    receipt.write_bytes(raw)
    activate_restored_runtime(restored.state_database)
    assert not restore_is_held(restored.state_database)
