"""Bounded, integrity checked offline package archives.

The archive is deliberately a transport envelope only.  Package contents are
validated as a normal package before publication and are never trusted merely
because they came from a ZIP file.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import tempfile
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from gitferry.application_package import (
    PackageArtifact,
    PackageError,
    inspect_package,
    package_path,
)
from gitferry.storage_capacity import CapacityPreflightError
from gitferry.transport import MAX_MANIFEST_BYTES, ManifestValidationError, _parse
from gitferry.transport_envelope import (
    ENVELOPE_NAME,
    MAX_ENVELOPE_BYTES,
    MAX_INVENTORY_FILES,
    SIGNATURE_BYTES,
    SIGNATURE_NAME,
    EnvelopeContext,
    VerifiedEnvelope,
    create_envelope,
    validate_inventory_names,
    verify_envelope,
)

PACKAGE_NAME = "package.json"
PACKAGE_DIGEST_NAME = "package.sha256"
_CHUNK = 1024 * 1024
_MAX_LEGACY_ARCHIVE_FILES = 10000


class ArchiveTrustError(PackageError):
    """The archive did not meet the local transport trust policy."""


class ArchiveStorageError(PackageError):
    """Archive extraction could not complete because local storage failed."""


@dataclass(frozen=True)
class ArchivePolicy:
    lookup: Callable[[str, str], Ed25519PublicKey]
    allow_legacy: Callable[[str, str], None]


@dataclass(frozen=True)
class ArchiveEvidence:
    archive_sha256: str
    purpose: str
    envelope: bytes | None = None
    signature: bytes | None = None
    key_id: str | None = None


def transport_purpose(document: dict[str, Any]) -> str:
    return "return" if document.get("mode") == "return" else "provision"


def envelope_context(document: dict[str, Any]) -> EnvelopeContext:
    return {
        "package_id": document["package_id"],
        "schema_version": document["schema_version"],
        "created_at": document["created_at"],
    }


def _safe_name(name: str) -> str:
    try:
        path = package_path(name)
    except (PackageError, TypeError) as exc:
        raise PackageError(f"unsafe package path: {name!r}") from exc
    if str(path) != name:
        raise PackageError(f"non-canonical package path: {name!r}")
    return name


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _publish_file(staging: Path, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise PackageError("archive destination already exists")
    try:
        os.link(staging, destination)
    except FileExistsError as exc:
        raise PackageError("archive destination already exists") from exc
    staging.unlink()
    _sync_directory(destination.parent)


def _rename_noreplace(staging: Path, destination: Path) -> None:
    """Atomically publish a directory without replacing a concurrent target."""
    import ctypes

    sys_platform = os.uname().sysname
    libc = ctypes.CDLL(None, use_errno=True)
    if sys_platform == "Linux":
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is None:
            raise PackageError("atomic no-replace directory publication is unavailable")
        renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        result = renameat2(-100, os.fsencode(staging), -100, os.fsencode(destination), 1)
    elif sys_platform == "Darwin":
        renamex_np = getattr(libc, "renamex_np", None)
        if renamex_np is None:
            raise PackageError("atomic no-replace directory publication is unavailable")
        renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex_np.restype = ctypes.c_int
        result = renamex_np(os.fsencode(staging), os.fsencode(destination), 4)
    else:
        raise PackageError("atomic no-replace directory publication is unsupported")
    if result != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise PackageError("package destination already exists")
        raise OSError(error, os.strerror(error))


def write_package_archive(
    directory: Path,
    destination: Path,
    *,
    signing_key: Ed25519PrivateKey | None = None,
    artifact: PackageArtifact | None = None,
) -> None:
    """Stream a validated package directory into an uncompressed ZIP archive."""
    if artifact is None:
        artifact = inspect_package(directory)
    elif (
        directory.is_symlink()
        or artifact.directory.is_symlink()
        or artifact.directory.resolve(strict=True) != directory.resolve(strict=True)
    ):
        raise PackageError("archive inventory does not match its package directory")
    controls: tuple[str, ...] = (ENVELOPE_NAME, SIGNATURE_NAME) if signing_key is not None else ()
    validate_inventory_names(
        (*artifact.files, *controls),
        limit=MAX_INVENTORY_FILES if controls else _MAX_LEGACY_ARCHIVE_FILES,
    )
    signed = (
        create_envelope(
            artifact.files,
            signing_key,
            purpose=transport_purpose(artifact.document),
            package=envelope_context(artifact.document),
        )
        if signing_key is not None
        else None
    )
    if destination.resolve().is_relative_to(directory.resolve()):
        raise PackageError("archive destination must be outside the source package")
    if destination.exists() or destination.is_symlink():
        raise PackageError("archive destination already exists")
    destination = destination.absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.part"
    try:
        descriptor = os.open(staging, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        with (
            os.fdopen(descriptor, "w+b") as stream,
            zipfile.ZipFile(
                stream, "w", compression=zipfile.ZIP_STORED, allowZip64=True
            ) as archive,
        ):
            for name in sorted(artifact.files):
                info = zipfile.ZipInfo(name)
                info.compress_type = zipfile.ZIP_STORED
                size = 0
                digest = hashlib.sha256()
                source_path = artifact.directory / PurePosixPath(name)
                source_fd = os.open(
                    source_path,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                )
                with (
                    os.fdopen(source_fd, "rb") as source,
                    archive.open(info, "w", force_zip64=True) as target,
                ):
                    details = os.fstat(source.fileno())
                    if (
                        not stat.S_ISREG(details.st_mode)
                        or details.st_size != artifact.files[name][0]
                    ):
                        raise PackageError("package file changed while archiving")
                    for chunk in iter(lambda: source.read(_CHUNK), b""):
                        size += len(chunk)
                        if size > artifact.files[name][0]:
                            raise PackageError("package file grew while archiving")
                        digest.update(chunk)
                        target.write(chunk)
                if (size, digest.hexdigest()) != artifact.files[name]:
                    raise PackageError(f"package file changed while archiving: {name}")
            if signed is not None:
                envelope, signature = signed
                archive.writestr(zipfile.ZipInfo(ENVELOPE_NAME), envelope)
                archive.writestr(zipfile.ZipInfo(SIGNATURE_NAME), signature)
            archive.close()
            stream.flush()
            os.fsync(stream.fileno())
        _publish_file(staging, destination)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


def estimate_package_archive_bytes(artifact: PackageArtifact, *, signing: bool = False) -> int:
    """Upper-bound stored ZIP bytes from an already-verified package inventory.

    Payload lengths are exact because the writer uses ZIP_STORED. The per-member
    allowance covers local/central headers, UTF-8 names, ZIP64 extras and end records.
    Signed exports reserve the maximum bounded envelope and signature lengths.
    """
    files = artifact.files
    names = list(files)
    control_bytes = 0
    if signing:
        names.extend((ENVELOPE_NAME, SIGNATURE_NAME))
        control_bytes = MAX_ENVELOPE_BYTES + SIGNATURE_BYTES
    payload_bytes = sum(item[0] for item in files.values()) + control_bytes
    encoded_name_bytes = sum(len(name.encode("utf-8")) for name in names)
    member_overhead = len(names) * (30 + 20 + 46 + 32)
    end_overhead = 128
    estimate = payload_bytes + (2 * encoded_name_bytes) + member_overhead + end_overhead
    if estimate > (1 << 63) - 1:
        raise PackageError("estimated package archive size exceeds supported bounds")
    return estimate


def _validate_zip_member(info: zipfile.ZipInfo) -> str:
    name = _safe_name(info.orig_filename)
    if info.is_dir() or info.compress_type != zipfile.ZIP_STORED or info.flag_bits & 0x1:
        raise PackageError(f"unsafe ZIP member: {name}")
    mode = (info.external_attr >> 16) & 0o170000
    if mode and mode != 0o100000:
        raise PackageError(f"ZIP member is not a regular file: {name}")
    return name


def _read_member(source: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        raise PackageError("archive control file exceeds its limit")
    with source.open(info, "r") as stream:
        return stream.read(limit + 1)


def _archive_digest(stream: BinaryIO, expected_size: int) -> str:
    digest = hashlib.sha256()
    remaining = expected_size
    while remaining:
        chunk = stream.read(min(_CHUNK, remaining))
        if not chunk:
            raise PackageError("archive ended before its recorded size")
        remaining -= len(chunk)
        digest.update(chunk)
    if stream.read(1):
        raise PackageError("archive grew during verification")
    return digest.hexdigest()


def _inspect_archive_trust(
    source: zipfile.ZipFile,
    infos: dict[str, zipfile.ZipInfo],
    policy: ArchivePolicy | None,
    archive_sha256: str,
) -> tuple[ArchiveEvidence | None, VerifiedEnvelope | None]:
    controls = {ENVELOPE_NAME, SIGNATURE_NAME}
    present = controls.intersection(infos)
    if present and (present != controls or policy is None):
        raise ArchiveTrustError("a signed archive requires both controls and local trust")
    if policy is None:
        return None, None
    try:
        if PACKAGE_NAME not in infos:
            raise PackageError("archive has no package descriptor")
        purpose = transport_purpose(
            _parse(_read_member(source, infos[PACKAGE_NAME], MAX_MANIFEST_BYTES))
        )
        if not present:
            policy.allow_legacy(archive_sha256, purpose)
            return ArchiveEvidence(archive_sha256, purpose), None
        raw = _read_member(source, infos[ENVELOPE_NAME], MAX_ENVELOPE_BYTES)
        signature = _read_member(source, infos[SIGNATURE_NAME], SIGNATURE_BYTES)
        verified = verify_envelope(raw, signature, policy.lookup, purpose=purpose)
        if set(verified.files) != set(infos) - controls or any(
            infos[name].file_size != size for name, (size, _) in verified.files.items()
        ):
            raise PackageError("signed inventory differs from archive contents")
        return ArchiveEvidence(archive_sha256, purpose, raw, signature, verified.key_id), verified
    except (PackageError, ManifestValidationError) as exc:
        raise ArchiveTrustError("archive signature or local trust verification failed") from exc


def _extract_member(
    source: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    name: str,
    target: Path,
    limit: int,
    used: list[int],
    expected: tuple[int, str] | None,
) -> None:
    path = target / PurePosixPath(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    digest = hashlib.sha256()
    try:
        with source.open(info, "r") as src, path.open("xb") as dst:
            for chunk in iter(lambda: src.read(_CHUNK), b""):
                count += len(chunk)
                used[0] += len(chunk)
                if count > info.file_size or used[0] > limit:
                    raise PackageError("archive exceeds byte limit")
                if expected is not None:
                    digest.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    if count != info.file_size:
        raise PackageError(f"ZIP member size mismatch: {name}")
    if expected is not None and (count, digest.hexdigest()) != expected:
        raise ArchiveTrustError("signed payload bytes differ from inventory")


def receive_package_archive(
    source: Path,
    destination: Path,
    *,
    max_bytes: int = 64 * 1024**3,
    max_files: int = _MAX_LEGACY_ARCHIVE_FILES,
    before_publish: Callable[[PackageArtifact], None] | None = None,
    policy: ArchivePolicy | None = None,
    before_trusted_publish: Callable[[PackageArtifact, ArchiveEvidence], None] | None = None,
    before_extract: Callable[[Path, int, int], None] | None = None,
    staging_parent: Path | None = None,
) -> PackageArtifact:
    """Safely receive a stored ZIP archive into a new package directory."""
    if before_trusted_publish is not None and policy is None:
        raise ValueError("trusted publication requires an archive policy")
    if max_bytes < 0 or max_files < 1:
        raise PackageError("archive limits must be positive")
    if destination.exists() or destination.is_symlink():
        raise PackageError("package destination already exists")
    destination = destination.absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if staging_parent is not None:
        parent_info = staging_parent.lstat()
        destination_parent = destination.parent.resolve(strict=True)
        if (
            stat.S_ISLNK(parent_info.st_mode)
            or not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.geteuid()
            or parent_info.st_mode & 0o077
            or parent_info.st_dev != destination.parent.stat().st_dev
            or staging_parent.parent.resolve(strict=True) != destination_parent
        ):
            raise PackageError("archive staging parent is not a private local directory")
    staging: Path | None = None
    try:
        source_fd = os.open(
            source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(source_fd, "rb") as input_stream:
            details = os.fstat(input_stream.fileno())
            if not stat.S_ISREG(details.st_mode):
                raise PackageError("archive source is not a regular file")
            if details.st_size > max_bytes:
                raise PackageError("archive exceeds byte limit")
            archive_sha256 = _archive_digest(input_stream, details.st_size) if policy else ""
            input_stream.seek(0)
            # CPython's bounded EOCD reader handles ZIP64 without materializing entries.
            # Limit the central directory before ZipFile builds its in-memory index.
            read_end = getattr(zipfile, "_EndRecData", None)
            if not callable(read_end):
                raise PackageError("bounded ZIP inspection is unavailable on this Python runtime")
            end_record = read_end(input_stream)
            if end_record is None:
                raise PackageError("archive has no end record")
            if end_record[4] > max_files or end_record[5] > max_files * 1024:
                raise PackageError("archive central directory exceeds its limit")
            input_stream.seek(0)
            with zipfile.ZipFile(input_stream, "r") as archive:
                infos = archive.infolist()
                if len(infos) > max_files:
                    raise PackageError("archive contains too many files")
                members: dict[str, zipfile.ZipInfo] = {}
                advertised = 0
                for info in infos:
                    name = _validate_zip_member(info)
                    if name in members:
                        raise PackageError(f"duplicate ZIP member: {name}")
                    members[name] = info
                    advertised += info.file_size
                member_limit = (
                    min(max_files, MAX_INVENTORY_FILES)
                    if ENVELOPE_NAME in members or SIGNATURE_NAME in members
                    else max_files
                )
                validate_inventory_names(members, limit=member_limit)
                if advertised > max_bytes:
                    raise PackageError("archive exceeds byte limit")
                evidence, verified = _inspect_archive_trust(
                    archive, members, policy, archive_sha256
                )
                if before_extract is not None:
                    allocated_bytes, allocated_inodes = _extraction_allocation(
                        members, destination.parent
                    )
                    before_extract(destination.parent, allocated_bytes, allocated_inodes)
                staging = Path(
                    tempfile.mkdtemp(
                        prefix=f".{destination.name}.",
                        dir=staging_parent if staging_parent is not None else destination.parent,
                    )
                )
                used = [0]
                for name, info in members.items():
                    if name not in {ENVELOPE_NAME, SIGNATURE_NAME}:
                        expected = verified.files[name] if verified is not None else None
                        _extract_member(archive, info, name, staging, max_bytes, used, expected)
            final_details = os.fstat(input_stream.fileno())
            if (details.st_size, details.st_mtime_ns, details.st_ctime_ns) != (
                final_details.st_size,
                final_details.st_mtime_ns,
                final_details.st_ctime_ns,
            ):
                raise PackageError("archive source changed during receipt")
        if staging is None:
            raise PackageError("archive extraction did not start")
        artifact = inspect_package(staging)
        if verified is not None and (
            artifact.files != verified.files
            or verified.package != envelope_context(artifact.document)
        ):
            raise ArchiveTrustError("signed inventory or context differs from the consumed package")
        if evidence is not None and evidence.purpose != transport_purpose(artifact.document):
            raise ArchiveTrustError("archive purpose differs from its inner package")
        for directory in sorted(
            (path for path in staging.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            _sync_directory(directory)
        _sync_directory(staging)
        if before_publish is not None:
            before_publish(artifact)
        if before_trusted_publish is not None and evidence is not None:
            before_trusted_publish(artifact, evidence)
        _rename_noreplace(staging, destination)
        _sync_directory(destination.parent)
        return PackageArtifact(
            destination, artifact.digest_sha256, artifact.document, artifact.files
        )
    except OSError as exc:
        if exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)}:
            raise ArchiveStorageError("package extraction ran out of storage") from exc
        raise PackageError("invalid package archive") from exc
    except (zipfile.BadZipFile, UnicodeError, EOFError) as exc:
        raise PackageError("invalid package archive") from exc
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def _extraction_allocation(members: dict[str, zipfile.ZipInfo], root: Path) -> tuple[int, int]:
    """Estimate allocated blocks and inodes for the validated extraction inventory."""
    controls = {ENVELOPE_NAME, SIGNATURE_NAME}
    try:
        capacity = os.statvfs(root)
    except OSError as exc:
        raise CapacityPreflightError("archive extraction capacity is unavailable") from exc
    block_size = max(capacity.f_bsize, capacity.f_frsize)
    if block_size <= 0:
        raise CapacityPreflightError("archive extraction capacity is unavailable")

    directory_children: dict[str, int] = {"": 0}
    allocation = 0
    file_count = 0
    for name, info in members.items():
        if name in controls:
            continue
        parts = PurePosixPath(name).parts
        parent = ""
        for part in parts[:-1]:
            directory = f"{parent}/{part}" if parent else part
            if directory not in directory_children:
                directory_children[directory] = 0
                directory_children[parent] += 1
            parent = directory
        directory_children[parent] += 1
        file_count += 1
        allocation += ((info.file_size + block_size - 1) // block_size) * block_size
        if allocation > (1 << 63) - 1:
            raise PackageError("archive extraction capacity exceeds supported bounds")

    # Reserve directory-entry space at a conservative fixed minimum per entry,
    # rounded independently for every directory, plus one block for directory metadata.
    for entries in directory_children.values():
        directory_bytes = block_size + entries * 512
        allocation += ((directory_bytes + block_size - 1) // block_size) * block_size
        if allocation > (1 << 63) - 1:
            raise PackageError("archive extraction capacity exceeds supported bounds")
    return allocation, file_count + len(directory_children)
