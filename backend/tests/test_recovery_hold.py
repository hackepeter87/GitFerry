import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from gitferry.api import create_app
from gitferry.recovery_hold import (
    RestoreHoldError,
    activate_restored_runtime,
    create_restore_hold,
    restore_is_held,
)
from gitferry.runtime import RuntimePaths, initialize_runtime
from gitferry.state_migrations import SCHEMA_VERSION


def _paths(root: Path) -> RuntimePaths:
    return RuntimePaths(root / "state" / "gitferry.sqlite3", root / "packages", root / "work")


def test_restore_hold_is_private_persistent_and_corruption_fails_closed(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    initialize_runtime(paths)
    create_restore_hold(paths.state_database)
    hold = paths.state_database.with_name("gitferry.sqlite3.restore-hold")

    assert restore_is_held(paths.state_database)
    assert hold.stat().st_mode & 0o777 == 0o600
    hold.write_bytes(b"corrupt")
    with pytest.raises(RestoreHoldError):
        restore_is_held(paths.state_database)


def test_managed_api_is_ready_but_does_not_start_worker_while_restore_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    initialize_runtime(paths)
    create_restore_hold(paths.state_database)
    monkeypatch.setenv("GITFERRY_RUNTIME_MANAGED", "1")
    monkeypatch.setenv("GITFERRY_STATE_DB", str(paths.state_database))
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(paths.package_directory))
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(paths.work_directory))

    with TestClient(create_app()) as client:
        health = client.get("/healthz")
        ready = client.get("/readyz")

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "iteration": 1}
    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ready",
        "mode": "managed",
        "schemaVersion": SCHEMA_VERSION,
        "restoreHeld": True,
    }


def test_explicit_activation_validates_runtime_then_clears_hold(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    initialize_runtime(paths)
    create_restore_hold(paths.state_database)

    activate_restored_runtime(paths.state_database)

    assert not restore_is_held(paths.state_database)


def test_restore_hold_rejects_symlink_sidecar_and_database(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    initialize_runtime(paths)
    hold = paths.state_database.with_name(paths.state_database.name + ".restore-hold")
    target = tmp_path / "hold-target"
    target.write_bytes(b"GITFERRY RESTORE HOLD v1\n")
    target.chmod(0o600)
    hold.symlink_to(target)

    with pytest.raises(RestoreHoldError):
        restore_is_held(paths.state_database)

    hold.unlink()
    database = tmp_path / "state-link.sqlite3"
    database.symlink_to(paths.state_database)
    with pytest.raises(RestoreHoldError):
        create_restore_hold(database)


def test_recovery_status_is_sanitized_and_activation_requires_confirmation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from gitferry.cli import main

    database = _paths(tmp_path).state_database
    initialize_runtime(_paths(tmp_path))
    assert main(["recovery", "status", "--database", str(database)]) == 0
    assert capsys.readouterr().out.strip() == '{"restoreHeld": false, "status": "ok"}'

    assert main(["recovery", "activate", "--database", str(database)]) == 2
    output = capsys.readouterr().out
    assert str(tmp_path) not in output
    assert '"error": "recovery operation failed"' in output


def test_recovery_cli_backup_and_restore_holds_fresh_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from gitferry.cli import main

    source = _paths(tmp_path / "source")
    initialize_runtime(source)
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(source.package_directory))
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(source.work_directory))
    backup = tmp_path / "backup-set"
    restored = tmp_path / "restored"

    assert (
        main(
            [
                "recovery",
                "backup",
                "--database",
                str(source.state_database),
                "--output",
                str(backup),
                "--confirm",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "backed_up"
    assert "backup_id" in report
    assert str(tmp_path) not in str(report)

    assert (
        main(
            ["recovery", "restore", "--backup", str(backup), "--output", str(restored), "--confirm"]
        )
        == 0
    )
    restore_report = json.loads(capsys.readouterr().out)
    assert restore_report["status"] == "restored"
    assert restore_report["activation_required"] is True
    assert restore_is_held(restored / "state" / "gitferry.sqlite3")


def test_activation_missing_runtime_volume_fails_without_creating_it(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    initialize_runtime(paths)
    create_restore_hold(paths.state_database)
    paths.work_directory.rmdir()

    with pytest.raises(RestoreHoldError):
        activate_restored_runtime(paths.state_database)

    assert not paths.work_directory.exists()
    assert restore_is_held(paths.state_database)


def test_corrupt_database_cli_failure_is_generic_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from gitferry.cli import main

    paths = _paths(tmp_path)
    initialize_runtime(paths)
    database = paths.state_database
    database.write_bytes(b"not a sqlite database")
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(paths.package_directory))
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(paths.work_directory))
    monkeypatch.delenv("GITFERRY_DATA_MOUNT", raising=False)
    output_path = tmp_path / "backup"
    assert (
        main(
            [
                "recovery",
                "backup",
                "--database",
                str(database),
                "--output",
                str(output_path),
                "--confirm",
            ]
        )
        == 2
    )
    output = capsys.readouterr().out
    assert json.loads(output) == {"status": "failed", "error": "recovery operation failed"}
    assert str(tmp_path) not in output
    assert not output_path.exists()


def test_activation_keeps_hold_until_enabled_profile_reference_is_available(tmp_path, monkeypatch):
    from gitferry.connection_profiles import ConnectionProfile, ProfileService

    root = tmp_path / "restored"
    database = root / "state/gitferry.sqlite3"
    paths = RuntimePaths(database, root / "packages", root / "work")
    state = initialize_runtime(paths).store
    create_restore_hold(database)
    ProfileService(state).create(
        ConnectionProfile("gitea", "Gitea", "https://gitea.invalid", "install", "synthetic-token")
    )
    credentials = tmp_path / "secrets"
    credentials.mkdir(mode=0o700)
    monkeypatch.setenv("GITFERRY_SECRET_DIR", str(credentials))
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(paths.package_directory))
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(paths.work_directory))
    monkeypatch.delenv("GITFERRY_DATA_MOUNT", raising=False)
    with pytest.raises(RestoreHoldError, match="validation failed"):
        activate_restored_runtime(database)
    assert restore_is_held(database)
    token = credentials / "synthetic-token"
    token.write_text("synthetic-test-token\n")
    token.chmod(0o600)
    activate_restored_runtime(database)
    assert not restore_is_held(database)


def test_activation_keeps_hold_on_unsafe_existing_storage_mode(tmp_path, monkeypatch):
    root = tmp_path / "restored"
    database = root / "state/gitferry.sqlite3"
    paths = RuntimePaths(database, root / "packages", root / "work")
    initialize_runtime(paths)
    create_restore_hold(database)
    paths.work_directory.chmod(0o755)
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(paths.package_directory))
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(paths.work_directory))
    monkeypatch.delenv("GITFERRY_DATA_MOUNT", raising=False)
    with pytest.raises(RestoreHoldError, match="validation failed"):
        activate_restored_runtime(database)
    assert restore_is_held(database)
