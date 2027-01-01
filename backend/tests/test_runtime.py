from __future__ import annotations

import io
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest
from gitferry.runtime import (
    RuntimePaths,
    RuntimeStorageError,
    initialize_runtime,
    refuse_mounted_subtree,
)
from gitferry.state_migrations import SCHEMA_VERSION
from gitferry.state_models import StateStoreError, UnsupportedSchemaVersion


def runtime_paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(
        state_database=tmp_path / "state" / "gitferry.sqlite3",
        package_directory=tmp_path / "packages",
        work_directory=tmp_path / "work",
    )


def test_fresh_runtime_storage_is_private_and_migrated(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path)

    context = initialize_runtime(paths)

    assert context.paths == paths
    assert context.store.connection_settings() == {
        "foreign_keys": 1,
        "journal_mode": "wal",
        "synchronous": 2,
    }
    connection = sqlite3.connect(paths.state_database)
    assert connection.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    connection.close()
    assert stat.S_IMODE(paths.state_database.stat().st_mode) == 0o600
    for directory in (
        paths.state_database.parent,
        paths.package_directory,
        paths.work_directory,
    ):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_runtime_paths_are_loaded_from_explicit_environment(tmp_path: Path) -> None:
    environment = {
        "GITFERRY_STATE_DB": str(tmp_path / "state" / "state.sqlite3"),
        "GITFERRY_PACKAGE_DIR": str(tmp_path / "package"),
        "GITFERRY_WORK_DIR": str(tmp_path / "work"),
    }

    assert RuntimePaths.from_environment(environment) == RuntimePaths(
        state_database=tmp_path / "state" / "state.sqlite3",
        package_directory=tmp_path / "package",
        work_directory=tmp_path / "work",
    )


def test_missing_data_mount_never_creates_replacement_directories(tmp_path: Path) -> None:
    data = tmp_path / "missing-transfer-mount"
    state = tmp_path / "missing-state-mount"
    paths = RuntimePaths.from_environment(
        {
            "GITFERRY_DATA_MOUNT": str(data),
            "GITFERRY_STATE_DB": str(state / "runtime.sqlite3"),
            "GITFERRY_PACKAGE_DIR": str(data / "packages"),
            "GITFERRY_WORK_DIR": str(data / "work"),
        }
    )
    assert paths.data_mount == data
    with pytest.raises(RuntimeStorageError, match="required state and transfer mounts"):
        initialize_runtime(paths)
    assert not data.exists()
    assert not state.exists()


def test_bounded_data_does_not_accept_same_filesystem_as_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    state = tmp_path / "state"
    data.mkdir()
    state.mkdir()
    monkeypatch.setattr(Path, "is_mount", lambda path: path in (data, state))

    paths = RuntimePaths(state / "runtime.sqlite3", data / "packages", data / "work", data)
    with pytest.raises(RuntimeStorageError, match="must use different filesystems"):
        initialize_runtime(paths)
    assert not paths.state_database.exists()
    assert not paths.package_directory.exists()


def test_bounded_data_refuses_database_bound_to_transfer_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    state = tmp_path / "state"
    data.mkdir()
    state.mkdir()
    database = state / "runtime.sqlite3"
    database.touch(mode=0o600)
    original = Path.stat

    def stat_on_test_mount(path: Path, *args, **kwargs):
        observed = original(path, *args, **kwargs)
        if path not in (data, database):
            return observed
        fields = list(observed)
        fields[2] = state.stat().st_dev + 1
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "is_mount", lambda path: path in (data, state))
    monkeypatch.setattr(Path, "stat", stat_on_test_mount)
    paths = RuntimePaths(database, data / "packages", data / "work", data)
    with pytest.raises(RuntimeStorageError, match="database files must stay on the state mount"):
        initialize_runtime(paths)
    assert not paths.package_directory.exists()


def test_mount_guard_detects_same_device_linux_bind_paths_with_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "capture"
    nested = work / "mounted child"
    nested.mkdir(parents=True)
    original_open = Path.open
    encoded = os.fsencode(nested.resolve()).replace(b" ", b"\\040")

    def mountinfo(path: Path, *args, **kwargs):
        if path == Path("/proc/self/mountinfo"):
            return io.BytesIO(b"45 32 0:44 / " + encoded + b" rw - tmpfs tmpfs rw\n")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "open", mountinfo)
    with pytest.raises(RuntimeStorageError, match="refusing to clean transfer work"):
        refuse_mounted_subtree(work)
    assert nested.is_dir()


@pytest.mark.parametrize(
    "paths",
    [
        RuntimePaths(Path("relative.sqlite3"), Path("/packages"), Path("/work")),
        RuntimePaths(Path("/state/db.sqlite3"), Path("relative-packages"), Path("/work")),
        RuntimePaths(Path("/state/db.sqlite3"), Path("/packages"), Path("relative-work")),
    ],
)
def test_runtime_rejects_relative_managed_paths(paths: RuntimePaths) -> None:
    with pytest.raises(RuntimeStorageError, match="must be absolute"):
        initialize_runtime(paths)


def test_runtime_rejects_overlapping_managed_directories(tmp_path: Path) -> None:
    paths = RuntimePaths(
        state_database=tmp_path / "state" / "gitferry.sqlite3",
        package_directory=tmp_path / "data",
        work_directory=tmp_path / "data" / "work",
    )

    with pytest.raises(RuntimeStorageError, match="must not overlap"):
        initialize_runtime(paths)


def test_runtime_rejects_symlinked_storage_component(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    symlink = tmp_path / "linked"
    symlink.symlink_to(real, target_is_directory=True)
    paths = RuntimePaths(
        state_database=symlink / "state" / "gitferry.sqlite3",
        package_directory=tmp_path / "packages",
        work_directory=tmp_path / "work",
    )

    with pytest.raises(RuntimeStorageError, match="symbolic link"):
        initialize_runtime(paths)


def test_runtime_rejects_read_only_required_directory(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path)
    paths.package_directory.mkdir(mode=0o700)
    paths.package_directory.chmod(0o500)
    try:
        with pytest.raises(RuntimeStorageError, match="not writable"):
            initialize_runtime(paths)
    finally:
        paths.package_directory.chmod(0o700)


def test_runtime_refuses_newer_schema_without_replacing_it(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path)
    paths.state_database.parent.mkdir(mode=0o700)
    connection = sqlite3.connect(paths.state_database)
    connection.execute("CREATE TABLE future_data (value TEXT NOT NULL)")
    connection.execute("INSERT INTO future_data VALUES ('keep-me')")
    connection.execute("PRAGMA user_version = 999")
    connection.commit()
    connection.close()
    paths.state_database.chmod(0o600)

    with pytest.raises(UnsupportedSchemaVersion, match="newer schema version 999"):
        initialize_runtime(paths)

    connection = sqlite3.connect(paths.state_database)
    assert connection.execute("SELECT value FROM future_data").fetchone() == ("keep-me",)
    connection.close()


def test_runtime_refuses_corrupt_database_without_replacing_it(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path)
    paths.state_database.parent.mkdir(mode=0o700)
    original = b"not-a-sqlite-database\x00keep-this"
    paths.state_database.write_bytes(original)
    paths.state_database.chmod(0o600)

    with pytest.raises(StateStoreError, match="cannot open state database"):
        initialize_runtime(paths)

    assert paths.state_database.read_bytes() == original


def test_runtime_refuses_database_with_corrupt_table_page(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path)
    context = initialize_runtime(paths)
    context.store.register_instance(
        "instance-a",
        "Synthetic instance A",
        "https://gitea-a.invalid",
        "installation-a",
    )

    connection = sqlite3.connect(paths.state_database)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
    root_page = int(
        connection.execute(
            "SELECT rootpage FROM sqlite_master WHERE type = 'table' AND name = 'instances'"
        ).fetchone()[0]
    )
    connection.close()

    page_offset = (root_page - 1) * page_size
    with paths.state_database.open("r+b") as database:
        database.seek(page_offset)
        database.write(bytes(page_size))

    with pytest.raises(StateStoreError, match="integrity validation failed"):
        initialize_runtime(paths)

    with paths.state_database.open("rb") as database:
        database.seek(page_offset)
        assert database.read(page_size) == bytes(page_size)


def test_runtime_refuses_current_version_with_incomplete_schema(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path)
    paths.state_database.parent.mkdir(mode=0o700)
    connection = sqlite3.connect(paths.state_database)
    connection.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    connection.executemany(
        "INSERT INTO schema_migrations VALUES (?, 'synthetic')",
        [(version,) for version in range(1, SCHEMA_VERSION + 1)],
    )
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    connection.commit()
    connection.close()
    paths.state_database.chmod(0o600)

    with pytest.raises(StateStoreError, match="schema does not match version"):
        initialize_runtime(paths)


def test_runtime_refuses_current_version_with_missing_required_column(
    tmp_path: Path,
) -> None:
    paths = runtime_paths(tmp_path)
    initialize_runtime(paths)
    connection = sqlite3.connect(paths.state_database)
    connection.execute("ALTER TABLE instances DROP COLUMN display_name")
    connection.commit()
    connection.close()

    with pytest.raises(StateStoreError, match="schema does not match version"):
        initialize_runtime(paths)


def test_runtime_rejects_existing_state_database_with_broad_permissions(
    tmp_path: Path,
) -> None:
    paths = runtime_paths(tmp_path)
    paths.state_database.parent.mkdir(mode=0o700)
    paths.state_database.touch(mode=0o644)
    os.chmod(paths.state_database, 0o644)

    with pytest.raises(RuntimeStorageError, match="permissions must be 0600"):
        initialize_runtime(paths)
