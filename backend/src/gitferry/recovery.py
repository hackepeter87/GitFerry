"""Local backup sets for quiesced runtime state and recorded transfer evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO

from gitferry import __version__
from gitferry.application_package import inspect_package, package_path
from gitferry.connection_profiles import _identifier
from gitferry.operations import acquire_database_lock, release_writer_lock
from gitferry.package_archive import _rename_noreplace, _sync_directory
from gitferry.package_uploads import INCOMING_PART_NAME, LEGACY_INCOMING_PART_NAME, PackageUploads
from gitferry.recovery_hold import create_restore_hold
from gitferry.runtime import (
    RuntimePaths,
    _reject_symlink_components,
    _validate_path_contract,
    refuse_mounted_subtree,
    validate_data_mount,
)
from gitferry.state_codec import canonical_json, now
from gitferry.state_migrations import SCHEMA_VERSION
from gitferry.state_store import StateStore, _apply_migrations, _schema_signature

_FORMAT = "gitferry.local-backup"
_DATABASE = "state/gitferry.sqlite3"
_ROOTS = ("state", "packages", "work")
_MANIFEST = "backup.json"
_DIGEST = "backup.json.sha256"
_MAX_MANIFEST = 32 * 1024**2
_MAX_FILES = 100_000
_MARGIN = 256 * 1024**2
_CHUNK = 1024**2
_APP_VERSION = re.compile(r"(\d{1,8})\.(\d{1,8})\.(\d{1,8})(?:rc(\d{1,8}))?\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_OPEN_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


class RecoveryError(ValueError):
    """An incomplete, incompatible, or unsafe backup or restore request."""


def _database_connection(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    return connection


def _database_version(connection: sqlite3.Connection) -> int:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if not 1 <= version <= SCHEMA_VERSION:
        raise RecoveryError("unsupported backup database schema")
    return version


@lru_cache(maxsize=SCHEMA_VERSION)
def _expected_structure(version: int) -> tuple[Any, ...]:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        _apply_migrations(connection, 0, version)
        return _structure(connection)


def _structure(connection: sqlite3.Connection) -> tuple[Any, ...]:
    # The state schema has no executable views or triggers. Do not execute migrations
    # on a backup database that introduces either or changes persisted table definitions.
    objects = tuple(
        tuple(row)
        for row in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema "
            "WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
        )
    )
    return objects, _schema_signature(connection)


def _migrate_verified_snapshot(database: Path, expected_version: int) -> StateStore:
    with closing(_database_connection(database)) as connection:
        if _database_version(connection) != expected_version:
            raise RecoveryError("backup database version disagrees with its inventory")
        connection.execute("PRAGMA trusted_schema = OFF")
        if _structure(connection) != _expected_structure(expected_version):
            raise RecoveryError("backup database does not match a supported schema")
        versions = tuple(
            row[0]
            for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")
        )
        if versions != tuple(range(1, expected_version + 1)):
            raise RecoveryError("backup database has inconsistent migration history")
        if [row[0] for row in connection.execute("PRAGMA integrity_check")] != [
            "ok"
        ] or connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RecoveryError("backup database integrity check failed")
    state = StateStore(database)
    state.validate_integrity()
    return state


def _seal_database(database: Path) -> None:
    with closing(sqlite3.connect(database, isolation_level=None)) as connection:
        if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
            raise RecoveryError("backup database checkpoint is busy")
        if connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise RecoveryError("could not seal the backup database")
    with database.open("rb") as stream:
        os.fsync(stream.fileno())


def _regular_file(path: Path, *, links: int = 1) -> os.stat_result:
    _reject_symlink_components(path)
    result = path.lstat()
    if not stat.S_ISREG(result.st_mode) or result.st_nlink != links:
        raise RecoveryError("backup member is not an independent regular file")
    return result


def _file_bytes(path: Path, limit: int) -> bytes:
    details = _regular_file(path)
    if details.st_size > limit:
        raise RecoveryError("backup control file exceeds its limit")
    with os.fdopen(os.open(path, _OPEN_READ), "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) != details.st_size:
        raise RecoveryError("backup control file changed while reading")
    return data


def _transfer_file(
    source: Path, target: Path | None, expected_size: int, *, alias: Path | None = None
) -> tuple[int, str]:
    prior = _archive_file_stat(source, alias)
    if prior.st_size != expected_size:
        raise RecoveryError("backup file size changed")
    if target is not None:
        missing = []
        parent = target.parent
        while not parent.is_dir():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
    with os.fdopen(os.open(source, _OPEN_READ), "rb") as reader:
        current = os.fstat(reader.fileno())
        identity = (prior.st_dev, prior.st_ino, prior.st_size, prior.st_ctime_ns)
        if (current.st_dev, current.st_ino, current.st_size, current.st_ctime_ns) != identity:
            raise RecoveryError("backup member changed before read")
        digest = hashlib.sha256()
        count = 0
        with _file_writer(target) as writer:
            for block in iter(lambda: reader.read(_CHUNK), b""):
                count += len(block)
                if count > expected_size:
                    raise RecoveryError("backup file grew during copy")
                digest.update(block)
                if writer is not None:
                    writer.write(block)
            if writer is not None:
                writer.flush()
                os.fsync(writer.fileno())
        finished = os.fstat(reader.fileno())
        if count != expected_size or finished.st_ctime_ns != prior.st_ctime_ns:
            raise RecoveryError("backup file changed during copy")
    return count, digest.hexdigest()


@contextmanager
def _file_writer(path: Path | None) -> Iterator[BinaryIO | None]:
    if path is None:
        yield None
        return
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as writer:
        yield writer


def _check_capacity(path: Path, required: int) -> None:
    space = os.statvfs(path)
    if required + max(_MARGIN, required // 10) > space.f_bavail * space.f_frsize:
        raise RecoveryError("insufficient backup or restore storage")


@contextmanager
def _fresh_tree(output: Path) -> Iterator[Path]:
    if not output.is_absolute() or ".." in output.parts:
        raise RecoveryError("backup destination must be an absolute fresh path")
    _reject_symlink_components(output)
    if output.exists() or not output.parent.is_dir():
        raise RecoveryError("backup destination exists or its parent is missing")
    with tempfile.TemporaryDirectory(prefix=".gitferry-recovery-", dir=output.parent) as temp:
        stage = Path(temp) / "result"
        stage.mkdir(mode=0o700)
        for name in _ROOTS:
            (stage / name).mkdir(mode=0o700)
        yield stage
        directories = [Path(path) for path, _, _ in os.walk(stage)]
        for directory in reversed(directories):
            _sync_directory(directory)
        _rename_noreplace(stage, output)
        _sync_directory(output.parent)


def _archive_file_stat(path: Path, alias: Path | None) -> os.stat_result:
    if alias is None:
        return _regular_file(path)
    observed = _regular_file(path, links=2)
    paired = _regular_file(alias, links=2)
    if (observed.st_dev, observed.st_ino) != (paired.st_dev, paired.st_ino):
        raise RecoveryError("known archive publication aliases do not match")
    return observed


def _confirmed_archive(
    directory: Path,
    names: tuple[str, ...],
    expected_size: int,
    digest: str,
    *,
    allowed_alias: str | None,
) -> tuple[Path, Path | None]:
    selected = next(
        (
            directory / name
            for name in names
            if (directory / name).exists() or (directory / name).is_symlink()
        ),
        None,
    )
    if selected is None or not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
        raise RecoveryError("registered recovery archive is missing or changed")
    alias = None
    if allowed_alias is not None and selected.name == names[0] and selected.lstat().st_nlink == 2:
        alias = directory / allowed_alias
    if _archive_file_stat(selected, alias).st_size != expected_size:
        raise RecoveryError("registered recovery archive is missing or changed")
    return selected, alias


class _Inventory:
    def __init__(self) -> None:
        self.files: dict[str, tuple[Path, tuple[int, str]]] = {}
        self.packages: dict[str, str] = {}
        self.uploads: set[str] = set()
        self.aliases: dict[str, Path] = {}

    def archive(
        self,
        member: str,
        directory: Path,
        names: tuple[str, ...],
        size: int,
        digest: str,
        *,
        allowed_alias: str | None,
    ) -> None:
        source, alias = _confirmed_archive(
            directory, names, size, digest, allowed_alias=allowed_alias
        )
        self.files[member] = source, (size, digest)
        if alias is not None:
            self.aliases[member] = alias

    def package(self, reference: str, digest: str) -> None:
        _identifier(reference)
        original = self.packages.setdefault(reference, digest)
        if original != digest:
            raise RecoveryError("saved package references disagree")

    def load(self, state: StateStore, paths: RuntimePaths) -> None:
        with state.read_connection() as connection:
            for reference, package_digest in connection.execute(
                "SELECT package_ref,digest_sha256 FROM package_receipts"
            ):
                self.package(reference, package_digest)
            staged_uploads: dict[str, str] = {}
            for reference, package_digest, archive_digest, status in connection.execute(
                "SELECT upload_id,package_digest,archive_sha256,status FROM package_uploads "
                "WHERE package_digest IS NOT NULL"
            ):
                _identifier(reference)
                candidate = paths.package_directory / reference
                if (
                    reference not in self.packages
                    and archive_digest is not None
                    and status != "ready"
                    and not candidate.exists()
                    and not candidate.is_symlink()
                ):
                    # Package proof may be committed just before its directory is published.
                    # Its verified ZIP is the required recovery material in this window.
                    staged_uploads[reference] = package_digest
                else:
                    self.package(reference, package_digest)
            for reference, package_digest in connection.execute(
                "SELECT package_ref,package_digest FROM transport_archive_evidence"
            ):
                if reference in staged_uploads:
                    if staged_uploads[reference] != package_digest:
                        raise RecoveryError("staged package digest disagrees with archive proof")
                else:
                    self.package(reference, package_digest)
            for row in connection.execute(
                "SELECT export_id,status,candidate_digest,package_digest FROM source_exports"
            ):
                reference = row["export_id"]
                _identifier(reference)
                canonical = paths.package_directory / reference
                if row["status"] == "captured":
                    self.package(reference, row["package_digest"])
                elif canonical.exists() or canonical.is_symlink():
                    self.package(reference, row["candidate_digest"])
            for row in connection.execute(
                "SELECT export_id,status,publish_started,candidate_digest,"
                "archive_sha256,archive_size "
                "FROM source_export_deliveries WHERE status='ready' OR publish_started=1 "
                "OR (candidate_digest IS NOT NULL AND archive_size IS NOT NULL)"
            ):
                reference = row["export_id"]
                _identifier(reference)
                directory = paths.work_directory / ".downloads" / reference
                final_archive = directory / "package.zip"
                if (
                    row["status"] != "ready"
                    and not row["publish_started"]
                    and not final_archive.exists()
                    and not final_archive.is_symlink()
                ):
                    continue
                names = (
                    ("package.zip", "candidate.zip") if row["publish_started"] else ("package.zip",)
                )
                self.archive(
                    f"work/.downloads/{reference}/package.zip",
                    directory,
                    names,
                    row["archive_size"],
                    row["archive_sha256"] or row["candidate_digest"],
                    allowed_alias="candidate.zip",
                )
            for row in connection.execute(
                "SELECT u.upload_id,u.archive_size,u.archive_sha256,u.status,"
                "u.staging_token,u.staging_db_device,u.staging_db_inode,"
                "r.archive_sha256 AS release_digest FROM package_uploads u "
                "LEFT JOIN upload_archive_releases r ON r.upload_id=u.upload_id "
                "WHERE u.archive_sha256 IS NOT NULL"
            ):
                reference = row["upload_id"]
                _identifier(reference)
                directory = paths.work_directory / ".uploads" / reference
                if row["release_digest"] is not None:
                    if row["status"] != "ready" or row["release_digest"] != row["archive_sha256"]:
                        raise RecoveryError("retention record disagrees with the upload receipt")
                    archive = directory / "archive.zip"
                    if not archive.exists() and not archive.is_symlink():
                        continue
                alias = None
                archive = directory / "archive.zip"
                if archive.exists() and archive.lstat().st_nlink == 2:
                    _reject_symlink_components(directory)
                    database_info = _regular_file(paths.state_database)
                    owner = (row["staging_token"], database_info.st_dev, database_info.st_ino)
                    if (
                        owner[0] is not None
                        and owner[1:] == (row["staging_db_device"], row["staging_db_inode"])
                        and PackageUploads._read_staging_token(directory / ".incoming.owner")
                        == owner
                    ):
                        alias = INCOMING_PART_NAME
                self.archive(
                    f"work/.uploads/{reference}/archive.zip",
                    directory,
                    ("archive.zip", INCOMING_PART_NAME, LEGACY_INCOMING_PART_NAME),
                    row["archive_size"],
                    row["archive_sha256"],
                    allowed_alias=alias,
                )
                self.uploads.add(reference)
        for reference, digest in self.packages.items():
            package = paths.package_directory / reference
            _reject_symlink_components(package)
            refuse_mounted_subtree(package)
            artifact = inspect_package(package)
            if artifact.digest_sha256 != digest:
                raise RecoveryError("registered package digest changed")
            for member, evidence in artifact.files.items():
                self.files[f"packages/{reference}/{member}"] = (package / member, evidence)


def _valid_member(name: str) -> None:
    parts = name.split("/")
    if name == _DATABASE:
        return
    if len(parts) >= 3 and parts[0] == "packages":
        _identifier(parts[1])
        package_path("/".join(parts[2:]))
    elif (
        len(parts) == 4
        and parts[0] == "work"
        and (parts[1], parts[3]) in {(".downloads", "package.zip"), (".uploads", "archive.zip")}
    ):
        _identifier(parts[2])
    else:
        raise RecoveryError("backup contains an unsupported member")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise RecoveryError("backup manifest contains duplicate keys")
        fields[key] = value
    return fields


def _member_names(files: Mapping[str, tuple[int, str]]) -> set[str]:
    if len(files) > _MAX_FILES or _DATABASE not in files:
        raise RecoveryError("backup file inventory is incomplete or too large")
    directories = set(_ROOTS)
    normalized: set[str] = set()
    for name in sorted(files):
        _valid_member(name)
        parts = name.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent in files:
                raise RecoveryError("backup member collides with a directory")
            directories.add(parent)
    for name in sorted(set(files) | directories):
        canonical = unicodedata.normalize("NFC", name).casefold()
        if canonical in normalized:
            raise RecoveryError("backup member has a case or normalization collision")
        normalized.add(canonical)
    return directories


def _version_order(value: str) -> tuple[int, int, int, bool, int]:
    match = _APP_VERSION.fullmatch(value)
    if match is None:
        raise RecoveryError("unsupported backup application version")
    major, minor, patch, candidate = match.groups()
    return int(major), int(minor), int(patch), candidate is None, int(candidate or 0)


def _read_manifest(root: Path) -> tuple[dict[str, Any], dict[str, tuple[int, str]]]:
    _reject_symlink_components(root)
    if not root.is_dir():
        raise RecoveryError("backup set is missing")
    refuse_mounted_subtree(root, allow_root=True)
    raw = _file_bytes(root / _MANIFEST, _MAX_MANIFEST)
    if _file_bytes(root / _DIGEST, 65) != (hashlib.sha256(raw).hexdigest() + "\n").encode("ascii"):
        raise RecoveryError("backup manifest digest does not match")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise RecoveryError("backup manifest is invalid") from exc
    if (
        not isinstance(document, dict)
        or set(document)
        != {
            "format",
            "version",
            "backup_id",
            "created_at",
            "gitferry_version",
            "source_schema",
            "database_schema",
            "files",
        }
        or document["format"] != _FORMAT
        or type(document["version"]) is not int
        or document["version"] != 1
        or not isinstance(document["backup_id"], str)
        or re.fullmatch(r"[0-9a-f]{32}", document["backup_id"]) is None
        or not isinstance(document["created_at"], str)
        or not isinstance(document["gitferry_version"], str)
        or type(document["source_schema"]) is not int
        or type(document["database_schema"]) is not int
        or not 1 <= document["source_schema"] <= document["database_schema"] <= SCHEMA_VERSION
        or not isinstance(document["files"], dict)
    ):
        raise RecoveryError("unsupported backup manifest or database schema")
    if _version_order(document["gitferry_version"]) > _version_order(__version__):
        raise RecoveryError("backup requires a newer application version")
    files: dict[str, tuple[int, str]] = {}
    for name, evidence in document["files"].items():
        if (
            not isinstance(evidence, list)
            or len(evidence) != 2
            or type(evidence[0]) is not int
            or not 0 <= evidence[0] < 2**63
            or not isinstance(evidence[1], str)
            or _SHA256.fullmatch(evidence[1]) is None
        ):
            raise RecoveryError("invalid backup file evidence")
        files[name] = (evidence[0], evidence[1])
    directories = _member_names(files)
    observed_files: set[str] = set()
    observed_directories: set[str] = set()

    def unreadable(error: OSError) -> None:
        raise RecoveryError("backup tree could not be read") from error

    for path, folders, names in os.walk(root, onerror=unreadable):
        directory = Path(path)
        for folder in folders:
            member = directory / folder
            if member.is_symlink():
                raise RecoveryError("backup contains a symbolic link")
            observed_directories.add(member.relative_to(root).as_posix())
        for name in names:
            member = directory / name
            relative = member.relative_to(root).as_posix()
            if relative not in files and relative not in {_MANIFEST, _DIGEST}:
                raise RecoveryError("backup contains an unexpected file")
            details = _regular_file(member)
            if relative in files and details.st_size != files[relative][0]:
                raise RecoveryError("backup member has an unexpected size")
            observed_files.add(relative)
    if observed_files != set(files) | {_MANIFEST, _DIGEST} or observed_directories != directories:
        raise RecoveryError("backup contains missing or unexpected entries")
    return document, files


def _write_control(path: Path, data: bytes) -> None:
    with _file_writer(path) as writer:
        if writer is None:
            raise RecoveryError("backup control file cannot be written")
        writer.write(data)
        writer.flush()
        os.fsync(writer.fileno())


def _stage_paths(root: Path) -> RuntimePaths:
    return RuntimePaths(root / _DATABASE, root / "packages", root / "work")


def _separate(left: Path, right: Path) -> None:
    if left == right or left in right.parents or right in left.parents:
        raise RecoveryError("backup, restore, and live storage paths must be separate")


def _snapshot_database(source: Path, target: Path) -> int:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    os.close(os.open(target, flags, 0o600))
    deadline = time.monotonic() + 120

    def check_deadline(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() >= deadline:
            raise RecoveryError("SQLite backup snapshot timed out")

    with (
        closing(_database_connection(source)) as live,
        closing(sqlite3.connect(target)) as backup,
    ):
        live.backup(backup, pages=128, progress=check_deadline)
    with closing(_database_connection(target)) as connection:
        return _database_version(connection)


def _report(document: Mapping[str, Any], state: StateStore, status: str) -> dict[str, Any]:
    with state.read_connection() as connection:
        operations = {
            row[0]: row[1]
            for row in connection.execute("SELECT status,count(*) FROM operations GROUP BY status")
        }
        profiles = connection.execute("SELECT count(*) FROM connection_profiles").fetchone()[0]
        directories = connection.execute(
            "SELECT count(*) FROM directory_configurations"
        ).fetchone()[0]
    return {
        "status": status,
        "backup_id": document["backup_id"],
        "source_schema": document["source_schema"],
        "database_schema": SCHEMA_VERSION,
        "files": len(document["files"]),
        "bytes": sum(item[0] for item in document["files"].values()),
        "operation_counts": operations,
        "external_prerequisites": {
            "connection_profiles": profiles,
            "directory_configurations": directories,
            "local_secret_ca_and_signer_mounts_required_as_configured": True,
        },
    }


def create_backup(paths: RuntimePaths, output: Path) -> dict[str, Any]:
    """Use SQLite's snapshot API and copy only referenced package and archive bytes."""
    _validate_path_contract(paths)
    validate_data_mount(paths)
    details = _regular_file(paths.state_database)
    for managed in (paths.state_database.parent, paths.package_directory, paths.work_directory):
        _separate(managed, output)
        if not managed.is_dir() or stat.S_IMODE(managed.stat().st_mode) & 0o077:
            raise RecoveryError("managed backup source must be a private directory")
    # The operator also stops the app. The lock prevents a concurrent transfer CLI
    # from changing recorded package bytes while the snapshot is being copied.
    lock = acquire_database_lock(paths.state_database)
    try:
        with _fresh_tree(output) as stage:
            wal = paths.state_database.with_name(paths.state_database.name + "-wal")
            wal_size = _regular_file(wal).st_size if wal.exists() or wal.is_symlink() else 0
            _check_capacity(stage, 2 * (details.st_size + wal_size))
            database = stage / _DATABASE
            version = _snapshot_database(paths.state_database, database)
            state = _migrate_verified_snapshot(database, version)
            inventory = _Inventory()
            inventory.load(state, paths)
            _seal_database(database)
            size = _regular_file(database).st_size
            files = {name: facts for name, (_, facts) in inventory.files.items()}
            files[_DATABASE] = _transfer_file(database, None, size)
            _member_names(files)
            _check_capacity(stage, sum(facts[0] for _, facts in inventory.files.values()))
            for name, (source, facts) in sorted(inventory.files.items()):
                if (
                    _transfer_file(
                        source, stage / name, facts[0], alias=inventory.aliases.get(name)
                    )
                    != facts
                ):
                    raise RecoveryError("registered backup bytes failed digest verification")
            document = {
                "format": _FORMAT,
                "version": 1,
                "backup_id": uuid.uuid4().hex,
                "created_at": now(),
                "gitferry_version": __version__,
                "source_schema": version,
                "database_schema": SCHEMA_VERSION,
                "files": files,
            }
            result = _report(document, state, "backed_up")
            # Reporting was the last open database connection. Seal again before hashing.
            _seal_database(database)
            files[_DATABASE] = _transfer_file(database, None, _regular_file(database).st_size)
            raw = (canonical_json(document) + "\n").encode("utf-8")
            if len(raw) > _MAX_MANIFEST:
                raise RecoveryError("backup manifest exceeds its limit")
            _write_control(stage / _MANIFEST, raw)
            _write_control(
                stage / _DIGEST, (hashlib.sha256(raw).hexdigest() + "\n").encode("ascii")
            )
            return result
    finally:
        release_writer_lock(lock)


def _rebind_local_upload_ownership(
    state: StateStore, paths: RuntimePaths, uploads: set[str]
) -> None:
    service = PackageUploads(state, paths)
    device, inode = service._database_identity()
    with state.transaction() as connection:
        connection.execute(
            "UPDATE package_uploads SET staging_token=NULL, "
            "staging_db_device=NULL, staging_db_inode=NULL"
        )
        for reference in sorted(uploads):
            token = secrets.token_hex(32)
            directory = paths.work_directory / ".uploads" / reference
            service._ensure_staging_token(directory, token, device, inode)
            connection.execute(
                "UPDATE package_uploads SET staging_token=?,staging_db_device=?,staging_db_inode=? "
                "WHERE upload_id=?",
                (token, device, inode, reference),
            )
        connection.execute(
            "UPDATE auth_sessions SET revoked_at=? WHERE revoked_at IS NULL", (now(),)
        )


def _activation_inventory_path(database: Path) -> Path:
    return database.with_name(database.name + ".restore-inventory.json")


def validate_restored_files(
    state: StateStore, paths: RuntimePaths, *, inventory_digest: str | None = None
) -> None:
    """Check the operator's restored mounts without writing missing recovery evidence."""
    inventory = _Inventory()
    inventory.load(state, paths)
    if inventory_digest is not None:
        raw = _file_bytes(_activation_inventory_path(paths.state_database), _MAX_MANIFEST)
        if hashlib.sha256(raw).hexdigest() != inventory_digest:
            raise RecoveryError("restore activation inventory digest changed")
        required = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
        actual = {name: list(facts) for name, (_, facts) in inventory.files.items()}
        if not isinstance(required, dict) or any(
            actual.get(name) != evidence for name, evidence in required.items()
        ):
            raise RecoveryError("restored mount does not contain the accepted recovery evidence")
    for name, (source, expected) in inventory.files.items():
        if (
            name.startswith("work/")
            and _transfer_file(source, None, expected[0], alias=inventory.aliases.get(name))
            != expected
        ):
            raise RecoveryError("restored archive digest does not match the saved receipt")


def restore_backup(backup: Path, output: Path) -> dict[str, Any]:
    """Validate the entire set in private staging and publish into a fresh root only."""
    if not backup.is_absolute() or ".." in backup.parts:
        raise RecoveryError("backup must be an absolute path")
    _separate(backup, output)
    document, files = _read_manifest(backup)
    with _fresh_tree(output) as stage:
        _check_capacity(stage, sum(size for size, _ in files.values()) + files[_DATABASE][0])
        for name, (size, digest) in sorted(files.items()):
            if _transfer_file(backup / name, stage / name, size) != (size, digest):
                raise RecoveryError("backup member digest does not match")
        paths = _stage_paths(stage)
        state = _migrate_verified_snapshot(paths.state_database, document["database_schema"])
        inventory = _Inventory()
        inventory.load(state, paths)
        if {name: facts for name, (_, facts) in inventory.files.items()} != {
            name: facts for name, facts in files.items() if name != _DATABASE
        }:
            raise RecoveryError("backup inventory does not match the saved state")
        _rebind_local_upload_ownership(state, paths, inventory.uploads)
        activation_inventory = canonical_json(
            {name: facts for name, facts in files.items() if name != _DATABASE}
        ).encode("utf-8")
        _write_control(_activation_inventory_path(paths.state_database), activation_inventory)
        create_restore_hold(
            paths.state_database, inventory_digest=hashlib.sha256(activation_inventory).hexdigest()
        )
        result = _report(document, state, "restored")
        _seal_database(paths.state_database)
        return {**result, "activation_required": True}
