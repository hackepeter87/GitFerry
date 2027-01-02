"""Persistent restore activation hold for recovered runtime databases."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from gitferry.connection_probe import LocalReferences
from gitferry.operations import acquire_database_lock, release_writer_lock
from gitferry.runtime import (
    RuntimePaths,
    _check_private_writable_directory,
    _validate_existing_database,
    _validate_path_contract,
    validate_data_mount,
)
from gitferry.state_store import StateStore

_HOLD_MAGIC = b"GITFERRY RESTORE HOLD v1\n"
_INVENTORY_DIGEST = re.compile(rb"[0-9a-f]{64}\n\Z")


class RestoreHoldError(RuntimeError):
    """A restore hold is unsafe, corrupt, or cannot be changed safely."""


def _hold_path(database: Path) -> Path:
    if not database.is_absolute() or ".." in database.parts:
        raise RestoreHoldError("restore hold path is invalid")
    if _has_symlink_component(database):
        raise RestoreHoldError("restore hold path is unsafe")
    hold = database.with_name(database.name + ".restore-hold")
    if _has_symlink_component(hold):
        raise RestoreHoldError("restore hold path is unsafe")
    return hold


def _has_symlink_component(path: Path) -> bool:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        if current.is_symlink():
            return True
    return False


def _sync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def create_restore_hold(database: Path, *, inventory_digest: str | None = None) -> None:
    """Create a private marker that keeps automatic runtime work disabled."""
    hold = _hold_path(database)
    if not database.is_file():
        raise RestoreHoldError("restored database is unavailable")
    encoded = b"" if inventory_digest is None else (inventory_digest + "\n").encode("ascii")
    if encoded and _INVENTORY_DIGEST.fullmatch(encoded) is None:
        raise RestoreHoldError("restore inventory digest is invalid")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(hold, flags, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_HOLD_MAGIC + encoded)
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(hold.parent)
    except FileExistsError:
        if _read_hold(database) == (inventory_digest,):
            return
        raise RestoreHoldError("restore hold cannot be created safely") from None
    except OSError as exc:
        raise RestoreHoldError("restore hold cannot be created safely") from exc


def restore_is_held(database: Path) -> bool:
    """Return whether the database has a valid persistent restore hold."""
    return _read_hold(database) is not None


def _read_hold(database: Path) -> tuple[str | None] | None:
    hold = _hold_path(database)
    try:
        descriptor = os.open(
            hold,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RestoreHoldError("restore hold cannot be inspected safely") from exc
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode) or stat.S_IMODE(details.st_mode) != 0o600:
            raise RestoreHoldError("restore hold is corrupt")
        if details.st_size not in (len(_HOLD_MAGIC), len(_HOLD_MAGIC) + 65):
            raise RestoreHoldError("restore hold is corrupt")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(len(_HOLD_MAGIC) + 66)
        if content == _HOLD_MAGIC:
            return (None,)
        digest = content.removeprefix(_HOLD_MAGIC)
        if not content.startswith(_HOLD_MAGIC) or _INVENTORY_DIGEST.fullmatch(digest) is None:
            raise RestoreHoldError("restore hold is corrupt")
        return (digest[:-1].decode("ascii"),)
    finally:
        os.close(descriptor)


def activate_restored_runtime(database: Path) -> None:
    """Validate the recovered runtime under its writer lock, then clear its hold."""
    hold = _hold_path(database)
    try:
        _validate_existing_database(database)
        descriptor = acquire_database_lock(database)
    except Exception as exc:
        raise RestoreHoldError("restored runtime validation failed") from exc
    try:
        binding = _read_hold(database)
        if binding is None:
            raise RestoreHoldError("database is not held for restore activation")
        environment_paths = RuntimePaths.from_environment()
        root = database.parent.parent
        paths = RuntimePaths(
            database,
            environment_paths.package_directory
            if os.environ.get("GITFERRY_PACKAGE_DIR")
            else root / "packages",
            environment_paths.work_directory
            if os.environ.get("GITFERRY_WORK_DIR")
            else root / "work",
            environment_paths.data_mount,
        )
        _validate_path_contract(paths)
        validate_data_mount(paths)
        for directory in (
            paths.state_database.parent,
            paths.package_directory,
            paths.work_directory,
        ):
            _check_private_writable_directory(directory)
        state = StateStore(database)
        state.validate_integrity()
        from gitferry.recovery import validate_restored_files

        validate_restored_files(state, paths, inventory_digest=binding[0])
        references = LocalReferences()
        with state.read_connection() as connection:
            for token, ca in connection.execute(
                "SELECT DISTINCT credential_ref,ca_ref FROM connection_profiles WHERE enabled=1"
            ):
                references.token(token)
                references.tls(ca)
        hold.unlink()
        _sync_directory(hold.parent)
    except RestoreHoldError:
        raise
    except Exception as exc:
        raise RestoreHoldError("restored runtime validation failed") from exc
    finally:
        release_writer_lock(descriptor)
