"""Durable file receipt; validating a package grants no target authority."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import stat
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from gitferry.application_package import PackageArtifact, PackageError, _digest, inspect_package
from gitferry.connection_profiles import _identifier
from gitferry.operations import OperationExecutor
from gitferry.package_archive import (
    ArchiveEvidence,
    ArchiveStorageError,
    ArchiveTrustError,
    _publish_file,
    _sync_directory,
    receive_package_archive,
)
from gitferry.package_trust import archive_policy, record_archive_evidence, verify_package_trust
from gitferry.runtime import RuntimePaths, refuse_mounted_subtree, validate_data_mount
from gitferry.state_codec import canonical_json, now
from gitferry.state_store import StateStore
from gitferry.storage_capacity import (
    CapacityDemand,
    CapacityPreflightError,
    CapacityReport,
    CapacityShortfallError,
)

CapacityCheck = Callable[[Sequence[CapacityDemand], Mapping[str, Path]], CapacityReport]
INCOMING_PART_NAME = "incoming.owned.part"
LEGACY_INCOMING_PART_NAME = "incoming.part"


class UploadConflict(PackageError):
    """Receipt identity or locally confirmed bytes disagree."""


class UploadLimit(PackageError):
    """The declared or received upload exceeds its configured bound."""


class UploadCancelled(PackageError):
    """The durable receipt records an explicit cancellation request."""


class PackageUploads:
    def __init__(
        self,
        state: StateStore,
        paths: RuntimePaths,
        *,
        max_bytes: int | None = None,
        require_trust: bool = False,
        capacity_check: CapacityCheck | None = None,
    ):
        self.state, self.paths = state, paths
        self.require_trust = require_trust
        self.capacity_check = capacity_check
        self.max_bytes = (
            max_bytes
            if max_bytes is not None
            else int(os.environ.get("GITFERRY_UPLOAD_MAX_BYTES", str(64 * 1024**3)))
        )
        if type(self.max_bytes) is not int or not 0 < self.max_bytes <= 64 * 1024**3:
            raise UploadLimit("upload limit must be positive and at most 64 GiB")

    def get(self, upload_id: str, *, summary: bool = True, events: bool = True) -> dict[str, Any]:
        _identifier(upload_id)
        with self.state.read_connection() as connection:
            connection.execute("BEGIN")
            row = connection.execute(
                "SELECT * FROM package_uploads WHERE upload_id=?", (upload_id,)
            ).fetchone()
            if row is None:
                raise KeyError("upload not found")
            result = dict(row)
            raw = result.pop("summary_json")
            result.pop("staging_token", None)
            result.pop("staging_db_device", None)
            result.pop("staging_db_inode", None)
            result["summary"] = json.loads(raw) if raw and summary else None
            result["package_ref"] = upload_id if result["status"] == "ready" else None
            if events:
                result["events"] = [
                    dict(event)
                    for event in connection.execute(
                        "SELECT event_id,action,from_status,to_status,occurred_at "
                        "FROM package_upload_events WHERE upload_id=? ORDER BY event_id",
                        (upload_id,),
                    )
                ]
        return result

    def list(self) -> list[dict[str, Any]]:
        with self.state.read_connection() as connection:
            ids = [
                row[0]
                for row in connection.execute(
                    "SELECT upload_id FROM package_uploads "
                    "ORDER BY created_at DESC,upload_id LIMIT 100"
                )
            ]
        return [self.get(identifier, summary=False, events=False) for identifier in ids]

    @staticmethod
    def _record_event(
        connection: Any,
        upload_id: str,
        action: str,
        from_status: str | None,
        to_status: str,
        occurred_at: str | None = None,
    ) -> None:
        connection.execute(
            "INSERT INTO package_upload_events "
            "(upload_id,action,from_status,to_status,occurred_at) VALUES (?,?,?,?,?)",
            (upload_id, action, from_status, to_status, occurred_at or now()),
        )

    def _directory(self, upload_id: str, *, create: bool = True) -> Path:
        _identifier(upload_id)
        root = self.paths.work_directory
        if root.is_symlink() or not root.is_dir():
            raise UploadConflict("upload storage is unavailable")
        for name in (".uploads", upload_id):
            child = root / name
            if child.is_symlink() or (child.exists() and not child.is_dir()):
                raise UploadConflict("upload storage is not an owned directory")
            if not child.exists():
                if not create:
                    return root
                child.mkdir(mode=0o700)
                _sync_directory(root)
            root = child
        return root

    def _failed(self, upload_id: str, code: str) -> None:
        with self.state.transaction() as connection:
            row = connection.execute(
                "SELECT status,error_code FROM package_uploads WHERE upload_id=?", (upload_id,)
            ).fetchone()
            changed = connection.execute(
                "UPDATE package_uploads SET status='failed',error_code=?,updated_at=? "
                "WHERE upload_id=? AND status!='ready' "
                "AND NOT (status='failed' AND error_code='upload-cancelled')",
                (code, now(), upload_id),
            ).rowcount
            if changed == 1 and row is not None and row["status"] != "failed":
                self._record_event(connection, upload_id, "failure", row["status"], "failed")

    def _check_not_cancelled(self, upload_id: str) -> None:
        with self.state.read_connection() as connection:
            row = connection.execute(
                "SELECT status,error_code FROM package_uploads WHERE upload_id=?",
                (upload_id,),
            ).fetchone()
        if (
            row is not None
            and row["status"] == "failed"
            and row["error_code"] == "upload-cancelled"
        ):
            raise UploadCancelled("upload was cancelled")

    def cancel(self, upload_id: str) -> dict[str, Any]:
        _identifier(upload_id)
        with self.state.transaction() as connection:
            row = connection.execute(
                "SELECT status,error_code FROM package_uploads WHERE upload_id=?", (upload_id,)
            ).fetchone()
            if row is None:
                raise KeyError("upload not found")
            if row["status"] == "ready":
                raise UploadConflict("a ready upload cannot be cancelled")
            if not (row["status"] == "failed" and row["error_code"] == "upload-cancelled"):
                from_status = row["status"]
                connection.execute(
                    "UPDATE package_uploads SET status='failed',error_code='upload-cancelled',"
                    "updated_at=? WHERE upload_id=? AND status!='ready'",
                    (now(), upload_id),
                )
                self._record_event(connection, upload_id, "cancel", from_status, "cancelled")
        return self.get(upload_id)

    @staticmethod
    def _decode_staging_marker(
        descriptor: int, *, allowed_links: tuple[int, ...] = (1,)
    ) -> tuple[str, int, int]:
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077
                or metadata.st_nlink not in allowed_links
                or metadata.st_size > 128
            ):
                raise UploadConflict("upload staging ownership is unproven")
            value = stream.read(129)
        try:
            version, device_text, inode_text, token, trailing = value.decode("ascii").split("\n")
        except (UnicodeDecodeError, ValueError) as exc:
            raise UploadConflict("upload staging ownership is unproven") from exc
        if (
            version != "gitferry-upload-v1"
            or trailing != ""
            or not device_text.isdecimal()
            or not inode_text.isdecimal()
            or len(device_text) > 20
            or len(inode_text) > 20
            or len(token) != 64
            or any(character not in "0123456789abcdef" for character in token)
        ):
            raise UploadConflict("upload staging ownership is unproven")
        return token, int(device_text), int(inode_text)

    @classmethod
    def _read_staging_token(
        cls, path: Path, *, allowed_links: tuple[int, ...] = (1,)
    ) -> tuple[str, int, int] | None:
        if not path.exists() and not path.is_symlink():
            return None
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
            return cls._decode_staging_marker(descriptor, allowed_links=allowed_links)
        except OSError as exc:
            raise UploadConflict("upload staging ownership is unavailable") from exc

    @classmethod
    def _read_staging_marker_at(
        cls,
        directory_fd: int,
        *,
        name: str = ".incoming.owner",
        allowed_links: tuple[int, ...] = (1,),
    ) -> tuple[tuple[str, int, int], tuple[int, int]] | None:
        try:
            descriptor = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise UploadConflict("upload staging ownership is unavailable") from exc
        try:
            metadata = os.fstat(descriptor)
            decoded = cls._decode_staging_marker(descriptor, allowed_links=allowed_links)
            return decoded, (metadata.st_dev, metadata.st_ino)
        except OSError as exc:
            raise UploadConflict("upload staging ownership is unavailable") from exc

    @classmethod
    def _ensure_staging_token(cls, directory: Path, token: str, device: int, inode: int) -> None:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        directory_fd = os.open(directory, flags)
        try:
            metadata = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077
            ):
                raise UploadConflict("upload staging directory is unavailable")
            cls._ensure_staging_token_at(directory_fd, token, device, inode)
        finally:
            os.close(directory_fd)

    @classmethod
    def _ensure_staging_token_at(
        cls,
        directory_fd: int,
        token: str,
        device: int,
        inode: int,
        *,
        marker_name: str = ".incoming.owner",
        protected_name: str | None = INCOMING_PART_NAME,
    ) -> None:
        if len(token) != 64 or any(character not in "0123456789abcdef" for character in token):
            raise UploadConflict("upload staging ownership is unproven")
        pending_name = f"{marker_name}.{token}.pending"
        expected = (token, device, inode)
        document = f"gitferry-upload-v1\n{device}\n{inode}\n{token}\n".encode("ascii")
        marker = cls._read_staging_marker_at(directory_fd, name=marker_name, allowed_links=(1, 2))
        try:
            pending = cls._read_staging_marker_at(
                directory_fd, name=pending_name, allowed_links=(1, 2)
            )
        except UploadConflict:
            if marker is not None:
                raise
            cls._discard_incomplete_pending_marker(
                directory_fd, pending_name, document, protected_name=protected_name
            )
            pending = None
        if marker is not None:
            marker_token, marker_identity = marker
            if marker_token != expected:
                raise UploadConflict("upload staging belongs to another local receipt")
            marker_metadata = os.stat(marker_name, dir_fd=directory_fd, follow_symlinks=False)
            if marker_metadata.st_nlink == 2:
                if pending is None or pending[0] != expected or pending[1] != marker_identity:
                    raise UploadConflict("upload staging ownership is unproven")
                pending_metadata = os.stat(pending_name, dir_fd=directory_fd, follow_symlinks=False)
                if pending_metadata.st_nlink != 2:
                    raise UploadConflict("upload staging ownership is unproven")
                os.unlink(pending_name, dir_fd=directory_fd)
                os.fsync(directory_fd)
                return
            if marker_metadata.st_nlink != 1:
                raise UploadConflict("upload staging ownership is unproven")
            if pending is not None:
                pending_metadata = os.stat(pending_name, dir_fd=directory_fd, follow_symlinks=False)
                if pending[0] != expected or pending_metadata.st_nlink != 1:
                    raise UploadConflict("upload staging ownership is unproven")
                os.unlink(pending_name, dir_fd=directory_fd)
                os.fsync(directory_fd)
            return
        if pending is not None:
            pending_metadata = os.stat(pending_name, dir_fd=directory_fd, follow_symlinks=False)
            if pending[0] != expected or pending_metadata.st_nlink != 1:
                raise UploadConflict("upload staging ownership is unproven")
        else:
            descriptor = os.open(
                pending_name,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=directory_fd,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(document)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory_fd)
        try:
            os.link(
                pending_name,
                marker_name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            cls._ensure_staging_token_at(
                directory_fd,
                token,
                device,
                inode,
                marker_name=marker_name,
                protected_name=protected_name,
            )
            return
        os.unlink(pending_name, dir_fd=directory_fd)
        os.fsync(directory_fd)

    @staticmethod
    def _discard_incomplete_pending_marker(
        directory_fd: int,
        name: str,
        expected: bytes,
        *,
        protected_name: str | None = INCOMING_PART_NAME,
    ) -> None:
        # A token-bound pending name may be restarted only when it is a private,
        # singly linked prefix of this database and receipt marker.
        if protected_name is not None:
            try:
                os.stat(protected_name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise UploadConflict("upload staging ownership is unproven")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            with os.fdopen(os.open(name, flags, dir_fd=directory_fd), "rb") as stream:
                current = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(current.st_mode)
                    or current.st_uid != os.geteuid()
                    or current.st_mode & 0o077
                    or current.st_nlink != 1
                    or current.st_size >= len(expected)
                    or not expected.startswith(stream.read(len(expected)))
                ):
                    raise UploadConflict("upload staging ownership is unproven")
            os.unlink(name, dir_fd=directory_fd)
            os.fsync(directory_fd)
        except OSError as error:
            raise UploadConflict("upload staging ownership is unproven") from error

    def _database_identity(self) -> tuple[int, int]:
        metadata = self.state.path.resolve(strict=True).stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise UploadConflict("local state identity is unavailable")
        return metadata.st_dev, metadata.st_ino

    def _prepare_extraction_parent(
        self,
        upload_id: str,
        *,
        root: Path | None = None,
        purpose: str = "package",
    ) -> Path | None:
        """Enroll one private staging parent and remove only its stale children."""
        if purpose not in {"package", "proof"}:
            raise ValueError("unsupported extraction staging purpose")
        with self.state.read_connection() as connection:
            receipt = connection.execute(
                "SELECT staging_token,staging_db_device,staging_db_inode,archive_size,"
                "archive_sha256 "
                "FROM package_uploads WHERE upload_id=?",
                (upload_id,),
            ).fetchone()
        if receipt is None:
            raise UploadConflict("upload receipt disappeared")
        token = receipt["staging_token"]
        device, inode = receipt["staging_db_device"], receipt["staging_db_inode"]
        if token is None and device is None and inode is None:
            if purpose != "proof":
                # Preserve the pre-marker path for old package-extraction receipts.
                return None
            archive_size, archive_sha256 = (
                receipt["archive_size"],
                receipt["archive_sha256"],
            )
            if (
                type(archive_size) is not int
                or not isinstance(archive_sha256, str)
                or len(archive_sha256) != 64
                or any(character not in "0123456789abcdef" for character in archive_sha256)
            ):
                raise UploadConflict("historical proof archive identity is unproven")
            device, inode = self._database_identity()
            token = hashlib.sha256(
                f"gitferry-proof-v1\n{upload_id}\n{archive_size}\n{archive_sha256}\n"
                f"{device}\n{inode}\n".encode("ascii")
            ).hexdigest()
        if (
            not isinstance(token, str)
            or len(token) != 64
            or any(character not in "0123456789abcdef" for character in token)
            or type(device) is not int
            or type(inode) is not int
            or (device, inode) != self._database_identity()
        ):
            raise UploadConflict("upload extraction ownership is unproven")

        root = root or self.paths.package_directory
        root_info = root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or root_info.st_uid != os.geteuid()
            or root_info.st_mode & 0o022
        ):
            raise UploadConflict("package extraction storage is not private")
        parent_prefix = ".gitferry-extract-" if purpose == "package" else ".gitferry-proof-"
        parent = root / f"{parent_prefix}{upload_id}-{token}"
        try:
            parent.mkdir(mode=0o700)
            _sync_directory(root)
        except FileExistsError:
            pass
        parent_info = parent.lstat()
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.geteuid()
            or parent_info.st_mode & 0o077
            or parent_info.st_dev != root_info.st_dev
        ):
            raise UploadConflict("package extraction parent ownership is unproven")

        marker_name = ".owner"
        marker_path = parent / marker_name
        pending_name = f"{marker_name}.{token}.pending"
        try:
            marker_path.lstat()
            marker_exists = True
        except FileNotFoundError:
            marker_exists = False
        if not marker_exists:
            with os.scandir(parent) as entries:
                names = {entry.name for entry in entries}
            if names - {pending_name}:
                raise UploadConflict("unmarked package extraction parent is not empty")

        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        directory_fd = os.open(parent, directory_flags)
        try:
            self._ensure_staging_token_at(
                directory_fd,
                token,
                device,
                inode,
                marker_name=marker_name,
                protected_name=None,
            )
            enrolled = self._read_staging_marker_at(directory_fd, name=marker_name)
            if enrolled is None or enrolled[0] != (token, device, inode):
                raise UploadConflict("package extraction parent ownership is unproven")
        finally:
            os.close(directory_fd)

        children = []
        child_prefix = f".{upload_id}." if purpose == "package" else f".{upload_id}.proof."
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.name == marker_name:
                    continue
                details = entry.stat(follow_symlinks=False)
                if (
                    not entry.name.startswith(child_prefix)
                    or not stat.S_ISDIR(details.st_mode)
                    or details.st_uid != os.geteuid()
                    or details.st_mode & 0o077
                    or details.st_dev != root_info.st_dev
                ):
                    raise UploadConflict("unexpected package extraction staging entry")
                children.append(Path(entry.path))
        if len(children) > 8 or not shutil.rmtree.avoids_symlink_attacks:
            raise UploadConflict("package extraction staging cannot be safely recovered")
        for child in children:
            refuse_mounted_subtree(child)
            shutil.rmtree(child)
        if children:
            _sync_directory(parent)
        return parent

    def _retire_empty_extraction_parent(self, parent: Path) -> None:
        """Retire the owned workspace after normal extraction or rejection."""
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        refuse_mounted_subtree(parent)
        directory_fd = os.open(parent, flags)
        try:
            if set(os.listdir(directory_fd)) != {".owner"}:
                return
            record = self._read_staging_marker_at(directory_fd, name=".owner")
            if record is None:
                return
            (token, device, inode), _ = record
            if (
                not parent.name.endswith(f"-{token}")
                or (device, inode) != self._database_identity()
            ):
                raise UploadConflict("upload extraction ownership is unproven")
            os.unlink(".owner", dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        parent.rmdir()
        _sync_directory(parent.parent)

    def _retire_archive_staging_alias(
        self,
        directory: Path,
        archive: Path,
        staging: Path,
        *,
        token: str,
        database_identity: tuple[int, int],
        reject_unmatched: bool = False,
    ) -> None:
        """Remove only the owned staging name left by an interrupted archive link."""
        if not (archive.exists() and staging.exists()):
            return
        if self._read_staging_token(directory / ".incoming.owner") != (
            token,
            *database_identity,
        ):
            raise UploadConflict("upload staging ownership is unproven")
        try:
            archive_info = archive.lstat()
            staging_info = staging.lstat()
        except OSError as exc:
            raise UploadConflict("upload staging ownership is unavailable") from exc
        if archive_info.st_dev != staging_info.st_dev or archive_info.st_ino != staging_info.st_ino:
            if reject_unmatched:
                raise UploadConflict("upload staging ownership is unproven")
            return
        if (
            not stat.S_ISREG(archive_info.st_mode)
            or not stat.S_ISREG(staging_info.st_mode)
            or archive_info.st_uid != os.geteuid()
            or staging_info.st_uid != os.geteuid()
            or archive_info.st_mode & 0o077
            or staging_info.st_mode & 0o077
            or archive_info.st_nlink != 2
            or staging_info.st_nlink != 2
        ):
            raise UploadConflict("upload staging ownership is unproven")
        staging.unlink()
        _sync_directory(directory)

    def _archive_was_released(self, upload_id: str, archive_sha256: str | None) -> bool:
        if archive_sha256 is None:
            return False
        with self.state.read_connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM upload_archive_releases WHERE upload_id=? AND archive_sha256=?",
                (upload_id, archive_sha256),
            ).fetchone()
        return row is not None

    def _check_capacity(self, demands: Sequence[CapacityDemand]) -> None:
        if self.capacity_check is None or not demands:
            return
        roots = {
            "work": self.paths.work_directory,
            "package": self.paths.package_directory,
        }
        selected_roots = {demand.stage: roots[demand.stage] for demand in demands}
        report = self.capacity_check(demands, selected_roots)
        if not report.fits:
            raise CapacityShortfallError(report)

    def _extraction_capacity_callback(
        self, stage: str, label: str
    ) -> Callable[[Path, int, int], None] | None:
        if self.capacity_check is None:
            return None

        def check(path: Path, allocated_bytes: int, inodes: int) -> None:
            self._check_capacity([CapacityDemand(stage, label, path, allocated_bytes, inodes)])

        return check

    def _receiving_capacity_demands(
        self, upload_id: str, archive_size: int
    ) -> Sequence[CapacityDemand]:
        staging_volume = self._directory(upload_id, create=False)
        demands = [CapacityDemand("work", "incoming-archive", staging_volume, archive_size)]
        destination = self.paths.package_directory / upload_id
        with self.state.read_connection() as connection:
            row = connection.execute(
                "SELECT package_digest FROM package_uploads WHERE upload_id=?", (upload_id,)
            ).fetchone()
            has_evidence = (
                connection.execute(
                    "SELECT 1 FROM transport_archive_evidence WHERE package_ref=?", (upload_id,)
                ).fetchone()
                is not None
            )
        retained = destination.exists() and row is not None and row["package_digest"] is not None
        if not retained and not destination.exists() and not destination.is_symlink():
            demands.append(
                CapacityDemand(
                    "package", "package-expansion", self.paths.package_directory, archive_size
                )
            )
        elif retained and self.require_trust and not has_evidence:
            demands.append(
                CapacityDemand("work", "archive-proof-expansion", staging_volume, archive_size)
            )
        return demands

    @contextmanager
    def receiving(self, upload_id: str, archive_size: int) -> Iterator[UploadSink]:
        _identifier(upload_id)
        if type(archive_size) is not int or not 0 < archive_size <= self.max_bytes:
            raise UploadLimit("archive size exceeds upload limit")
        # One active application executor, including CLI, remains the supported
        # scope. HTTP body/disk work holds the file lock, never a SQLite transaction.
        with OperationExecutor(self.state, "upload-" + uuid.uuid4().hex) as executor:
            validate_data_mount(self.paths)
            with self.state.read_connection() as connection:
                row = connection.execute(
                    "SELECT archive_size,status,archive_sha256,package_digest,summary_json,"
                    "error_code,"
                    "staging_token,staging_db_device,staging_db_inode "
                    "FROM package_uploads WHERE upload_id=?",
                    (upload_id,),
                ).fetchone()
            if row is not None:
                if row["archive_size"] != archive_size:
                    raise UploadConflict("upload ID already has a different declared size")
                if row["status"] == "ready" and self._archive_was_released(
                    upload_id, row["archive_sha256"]
                ):
                    raise UploadConflict("released archive cannot be replaced by a PUT")
                replay_confirmed = row["archive_sha256"] is not None and row["status"] in {
                    "validating",
                    "ready",
                    "failed",
                }
                if (
                    row["status"] == "failed"
                    and row["error_code"] == "upload-cancelled"
                    and row["archive_sha256"] is not None
                ):
                    raise UploadConflict("confirmed archive is retained; resume validation")
                if not replay_confirmed and (
                    row["status"] not in {"receiving", "failed"}
                    or row["archive_sha256"] is not None
                    or row["package_digest"] is not None
                    or row["summary_json"] is not None
                ):
                    raise UploadConflict("confirmed upload data cannot be replaced")
            else:
                replay_confirmed = False
            try:
                self._check_capacity(self._receiving_capacity_demands(upload_id, archive_size))
            except (CapacityPreflightError, CapacityShortfallError):
                self.state.end_executor_session(executor.executor_id)
                raise
            directory = self._directory(upload_id)
            validate_data_mount(self.paths, directory)
            staging = directory / INCOMING_PART_NAME
            marker = directory / ".incoming.owner"
            confirmed_archive = directory / "archive.zip"
            if (
                confirmed_archive.exists() or confirmed_archive.is_symlink()
            ) and not replay_confirmed:
                raise UploadConflict("confirmed upload data cannot be replaced")
            if row is None or row["staging_token"] is None:
                if (
                    staging.exists()
                    or staging.is_symlink()
                    or marker.exists()
                    or marker.is_symlink()
                ):
                    raise UploadConflict("legacy upload staging ownership is unproven")
            if row is None or row["staging_token"] is None:
                staging_token = secrets.token_hex(32)
                staging_db_device, staging_db_inode = self._database_identity()
            else:
                staging_token = row["staging_token"]
                staging_db_device = row["staging_db_device"]
                staging_db_inode = row["staging_db_inode"]
                if staging_db_device is None or staging_db_inode is None:
                    raise UploadConflict("legacy upload staging ownership is unproven")
                if (staging_db_device, staging_db_inode) != self._database_identity():
                    raise UploadConflict("upload staging belongs to another local state file")
                existing_marker = self._read_staging_token(marker, allowed_links=(1, 2))
                if existing_marker is not None and existing_marker != (
                    staging_token,
                    staging_db_device,
                    staging_db_inode,
                ):
                    raise UploadConflict("upload staging belongs to another local receipt")
                if existing_marker is None and (staging.exists() or staging.is_symlink()):
                    raise UploadConflict("upload staging ownership is unproven")
            if staging.is_symlink() or (staging.exists() and not staging.is_file()):
                raise UploadConflict("upload staging is not a regular file")
            if staging.exists():
                staging_metadata = staging.stat()
                if staging_metadata.st_nlink != 1 or staging_metadata.st_mode & 0o077:
                    raise UploadConflict("upload staging ownership is unproven")
                if staging_metadata.st_uid != os.geteuid():
                    raise UploadConflict("upload staging ownership is unproven")
            staged_status = row["status"] if row is not None else "failed"
            staged_error = row["error_code"] if row is not None else "upload-not-confirmed"
            retrying_cancel = not replay_confirmed and staged_error == "upload-cancelled"
            if retrying_cancel:
                # Acknowledge this explicit retry before staging. A subsequent cancel becomes
                # distinguishable without reporting a new receive before marker publication.
                staged_error = "upload-not-confirmed"
            with self.state.transaction() as connection:
                current = connection.execute(
                    "SELECT archive_size,status,archive_sha256,package_digest,summary_json,"
                    "error_code,"
                    "staging_token,staging_db_device,staging_db_inode "
                    "FROM package_uploads WHERE upload_id=?",
                    (upload_id,),
                ).fetchone()
                if row is None and current is None:
                    timestamp = now()
                    connection.execute(
                        "INSERT INTO package_uploads "
                        "(upload_id,archive_size,status,archive_sha256,package_digest,"
                        "summary_json,error_code,created_at,updated_at,staging_token,"
                        "staging_db_device,staging_db_inode) "
                        "VALUES (?,?,'failed',NULL,NULL,NULL,'upload-not-confirmed',?,?,?,?,?)",
                        (
                            upload_id,
                            archive_size,
                            timestamp,
                            timestamp,
                            staging_token,
                            staging_db_device,
                            staging_db_inode,
                        ),
                    )
                    self._record_event(connection, upload_id, "created", None, "failed", timestamp)
                elif (
                    row is None
                    or current is None
                    or (
                        current["archive_size"] != archive_size
                        or current["status"] != row["status"]
                        or current["archive_sha256"] != row["archive_sha256"]
                        or current["package_digest"] != row["package_digest"]
                        or current["summary_json"] != row["summary_json"]
                        or current["error_code"] != row["error_code"]
                        or current["staging_token"] not in (None, staging_token)
                        or current["staging_db_device"] not in (None, staging_db_device)
                        or current["staging_db_inode"] not in (None, staging_db_inode)
                    )
                ):
                    raise UploadConflict("upload changed while receiving was prepared")
                else:
                    changed = connection.execute(
                        "UPDATE package_uploads SET error_code=?,staging_token=?,"
                        "staging_db_device=?,staging_db_inode=? WHERE upload_id=?",
                        (
                            staged_error,
                            staging_token,
                            staging_db_device,
                            staging_db_inode,
                            upload_id,
                        ),
                    ).rowcount
                    if (
                        changed == 1
                        and current["status"] in {"failed", "receiving"}
                        and not replay_confirmed
                    ):
                        was_cancelled = (
                            current["status"] == "failed"
                            and current["error_code"] == "upload-cancelled"
                        )
                        self._record_event(
                            connection,
                            upload_id,
                            "retry",
                            "cancelled" if was_cancelled else current["status"],
                            "failed" if was_cancelled else current["status"],
                        )
            try:
                self._ensure_staging_token(
                    directory, staging_token, staging_db_device, staging_db_inode
                )
            except (OSError, UploadConflict):
                if retrying_cancel:
                    with self.state.transaction() as connection:
                        restored = connection.execute(
                            "UPDATE package_uploads SET error_code='upload-cancelled' "
                            "WHERE upload_id=? AND status='failed' AND error_code=?",
                            (upload_id, staged_error),
                        ).rowcount
                        if restored == 1:
                            self._record_event(
                                connection,
                                upload_id,
                                "retry_failed",
                                "failed",
                                "cancelled",
                            )
                raise
            if replay_confirmed:
                self._retire_archive_staging_alias(
                    directory,
                    confirmed_archive,
                    staging,
                    token=staging_token,
                    database_identity=(staging_db_device, staging_db_inode),
                    reject_unmatched=True,
                )
                if not confirmed_archive.exists() and staging.exists():
                    if (
                        not staging.is_file()
                        or staging.is_symlink()
                        or _digest(staging, limit=archive_size)
                        != (archive_size, row["archive_sha256"])
                    ):
                        raise UploadConflict("confirmed upload candidate changed")
                    _publish_file(staging, confirmed_archive)
            if not replay_confirmed:
                with self.state.transaction() as connection:
                    current_status = connection.execute(
                        "SELECT status FROM package_uploads WHERE upload_id=?", (upload_id,)
                    ).fetchone()
                    changed = connection.execute(
                        "UPDATE package_uploads SET status='receiving',error_code=NULL,"
                        "updated_at=? "
                        "WHERE upload_id=? AND status=? AND error_code IS ? "
                        "AND archive_sha256 IS NULL AND package_digest IS NULL "
                        "AND summary_json IS NULL AND staging_token=? "
                        "AND staging_db_device=? AND staging_db_inode=?",
                        (
                            now(),
                            upload_id,
                            staged_status,
                            staged_error,
                            staging_token,
                            staging_db_device,
                            staging_db_inode,
                        ),
                    ).rowcount
                    if (
                        changed == 1
                        and current_status is not None
                        and current_status["status"] != "receiving"
                    ):
                        self._record_event(
                            connection,
                            upload_id,
                            "receiving",
                            current_status["status"],
                            "receiving",
                        )
                if changed != 1:
                    self._check_not_cancelled(upload_id)
                    raise UploadConflict("upload changed while receiving was prepared")
            else:
                self._check_not_cancelled(upload_id)
            staging.unlink(missing_ok=True)
            descriptor = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                sink = UploadSink(self, upload_id, archive_size, staging, stream)
                try:
                    yield sink
                except BaseException as error:
                    self._failed(upload_id, "upload-not-confirmed")
                    if isinstance(error, (CapacityPreflightError, CapacityShortfallError)):
                        self.state.end_executor_session(executor.executor_id)
                    raise
                finally:
                    current = self.get(upload_id)
                    if (
                        current["archive_sha256"] is None
                        or staging.is_symlink()
                        or not staging.is_file()
                    ):
                        staging.unlink(missing_ok=True)
                    elif _digest(staging, limit=archive_size) != (
                        archive_size,
                        current["archive_sha256"],
                    ):
                        staging.unlink(missing_ok=True)
            if not sink.finished:
                self._failed(upload_id, "upload-incomplete")

    def resume(
        self, upload_id: str, *, after_publish_hook: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        with OperationExecutor(self.state, "upload-resume-" + uuid.uuid4().hex) as executor:
            try:
                with self.state.transaction() as connection:
                    row = connection.execute(
                        "SELECT status,error_code,archive_sha256 FROM package_uploads "
                        "WHERE upload_id=?",
                        (upload_id,),
                    ).fetchone()
                    if (
                        row is not None
                        and row["archive_sha256"] is not None
                        and row["status"] == "failed"
                        and row["error_code"] == "upload-cancelled"
                    ):
                        updated = now()
                        connection.execute(
                            "UPDATE package_uploads SET status='validating',error_code=NULL,"
                            "updated_at=? WHERE upload_id=? AND status=? "
                            "AND archive_sha256 IS NOT NULL",
                            (updated, upload_id, row["status"]),
                        )
                        self._record_event(
                            connection, upload_id, "resume", "cancelled", "validating", updated
                        )
                    elif row is not None and row["archive_sha256"] is not None:
                        if row["status"] == "validating":
                            self._record_event(
                                connection, upload_id, "resume", "validating", "validating"
                            )
                        elif row["status"] == "failed":
                            self._record_event(connection, upload_id, "resume", "failed", "failed")
                return self._validate(upload_id, after_publish_hook=after_publish_hook)
            except (CapacityPreflightError, CapacityShortfallError):
                self.state.end_executor_session(executor.executor_id)
                raise

    def _validate(
        self, upload_id: str, *, after_publish_hook: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        job = self.get(upload_id)
        self._check_not_cancelled(upload_id)
        validate_data_mount(self.paths)
        directory = self._directory(upload_id)
        validate_data_mount(self.paths, directory)
        archive = directory / "archive.zip"
        try:
            if job["archive_sha256"] is None:
                raise UploadConflict("upload incomplete; select the file and retry")
            if not archive.exists() and not archive.is_symlink():
                if job["status"] == "ready" and self._archive_was_released(
                    upload_id, job["archive_sha256"]
                ):
                    package_root = self.paths.package_directory
                    destination = package_root / upload_id
                    if (
                        package_root.is_symlink()
                        or not package_root.is_dir()
                        or destination.is_symlink()
                        or not destination.is_dir()
                    ):
                        raise UploadConflict("released upload package is unavailable")
                    validate_data_mount(self.paths, package_root)
                    try:
                        artifact = inspect_package(destination)
                    except PackageError as exc:
                        raise UploadConflict("published package changed") from exc
                    if artifact.digest_sha256 != job["package_digest"]:
                        raise UploadConflict("published package changed")
                    summary = job["summary"] or {}
                    if self.require_trust:
                        with self.state.transaction() as connection:
                            summary["transport_trust"] = verify_package_trust(
                                self.state, connection, upload_id, artifact
                            )
                            connection.execute(
                                "UPDATE package_uploads SET summary_json=?,updated_at=? "
                                "WHERE upload_id=? AND status='ready'",
                                (canonical_json(summary), now(), upload_id),
                            )
                    return self.get(upload_id)
                candidates = (
                    directory / INCOMING_PART_NAME,
                    directory / LEGACY_INCOMING_PART_NAME,
                )
                staging = next(
                    (
                        candidate
                        for candidate in candidates
                        if candidate.is_file()
                        and not candidate.is_symlink()
                        and _digest(candidate, limit=job["archive_size"])
                        == (job["archive_size"], job["archive_sha256"])
                    ),
                    None,
                )
                if staging is None:
                    raise UploadConflict("upload candidate changed")
                _publish_file(staging, archive)
            with self.state.read_connection() as connection:
                receipt = connection.execute(
                    "SELECT staging_token,staging_db_device,staging_db_inode "
                    "FROM package_uploads WHERE upload_id=?",
                    (upload_id,),
                ).fetchone()
            if receipt is None:
                raise UploadConflict("upload receipt disappeared")
            self._retire_archive_staging_alias(
                directory,
                archive,
                directory / INCOMING_PART_NAME,
                token=receipt["staging_token"] or "",
                database_identity=(
                    receipt["staging_db_device"] or 0,
                    receipt["staging_db_inode"] or 0,
                ),
            )
            if _digest(archive, limit=job["archive_size"]) != (
                job["archive_size"],
                job["archive_sha256"],
            ):
                raise UploadConflict("confirmed upload bytes changed")
            root = self.paths.package_directory
            if root.is_symlink() or not root.is_dir():
                raise UploadConflict("package storage is unavailable")
            validate_data_mount(self.paths, root)
            destination = root / upload_id
            proof_parent = (
                self._prepare_extraction_parent(upload_id, root=directory, purpose="proof")
                if self.require_trust
                else None
            )

            def remember(
                artifact: PackageArtifact, evidence: ArchiveEvidence | None = None
            ) -> None:
                self._check_not_cancelled(upload_id)
                with self.state.transaction() as connection:
                    if evidence is not None:
                        if evidence.archive_sha256 != job["archive_sha256"]:
                            raise ArchiveTrustError(
                                "verified archive differs from the saved upload"
                            )
                        record_archive_evidence(connection, upload_id, artifact, evidence)
                    connection.execute(
                        "UPDATE package_uploads SET package_digest=?,updated_at=? "
                        "WHERE upload_id=?",
                        (artifact.digest_sha256, now(), upload_id),
                    )

            def before_extract(parent: Path, allocated_bytes: int, allocated_inodes: int) -> None:
                self._check_not_cancelled(upload_id)
                check = self._extraction_capacity_callback("package", "package-expansion")
                if check is not None:
                    check(parent, allocated_bytes, allocated_inodes)

            def before_proof_extract(
                parent: Path, allocated_bytes: int, allocated_inodes: int
            ) -> None:
                self._check_not_cancelled(upload_id)
                check = self._extraction_capacity_callback("work", "archive-proof-expansion")
                if check is not None:
                    check(parent, allocated_bytes, allocated_inodes)

            if destination.exists() or destination.is_symlink():
                if destination.is_symlink() or job["package_digest"] is None:
                    raise UploadConflict("unproven destination cannot be adopted")
                artifact = inspect_package(destination)
                if artifact.digest_sha256 != job["package_digest"]:
                    raise UploadConflict("published package changed")
                if self.require_trust:
                    with self.state.read_connection() as connection:
                        evidence_present = connection.execute(
                            "SELECT 1 FROM transport_archive_evidence WHERE package_ref=?",
                            (upload_id,),
                        ).fetchone()
                    if evidence_present is None:

                        def adopt(candidate: PackageArtifact, evidence: ArchiveEvidence) -> None:
                            if (
                                candidate.digest_sha256 != artifact.digest_sha256
                                or candidate.files != artifact.files
                            ):
                                raise ArchiveTrustError(
                                    "published package differs from the saved archive"
                                )
                            remember(artifact, evidence)

                        if proof_parent is None:
                            raise UploadConflict("upload proof ownership is unproven")
                        proof_work = Path(
                            tempfile.mkdtemp(prefix=f".{upload_id}.proof.", dir=proof_parent)
                        )
                        try:
                            staging_parent = proof_work / ".extract"
                            staging_parent.mkdir(mode=0o700)
                            _sync_directory(proof_work)
                            receive_package_archive(
                                archive,
                                proof_work / "verified",
                                max_bytes=self.max_bytes,
                                policy=archive_policy(self.state),
                                before_trusted_publish=adopt,
                                before_extract=before_proof_extract,
                                staging_parent=staging_parent,
                            )
                        finally:
                            refuse_mounted_subtree(proof_work)
                            shutil.rmtree(proof_work)
            else:
                extraction_parent = self._prepare_extraction_parent(upload_id)
                try:
                    artifact = receive_package_archive(
                        archive,
                        destination,
                        max_bytes=self.max_bytes,
                        before_publish=None if self.require_trust else remember,
                        policy=archive_policy(self.state) if self.require_trust else None,
                        before_trusted_publish=remember if self.require_trust else None,
                        before_extract=before_extract,
                        staging_parent=extraction_parent,
                    )
                finally:
                    if extraction_parent is not None:
                        self._retire_empty_extraction_parent(extraction_parent)
            if after_publish_hook is not None:
                after_publish_hook()
            document = artifact.document
            summary = {
                name: document[name]
                for name in ("package_id", "sender", "recipient", "limitations")
            }
            summary.update(
                repositories=[item["repository"] for item in document["repositories"]],
                metadata_present=document.get("metadata") is not None,
                inventory_complete=False,
            )
            with self.state.transaction() as connection:
                if self.require_trust:
                    summary["transport_trust"] = verify_package_trust(
                        self.state, connection, upload_id, artifact
                    )
                row = connection.execute(
                    "SELECT status FROM package_uploads WHERE upload_id=?", (upload_id,)
                ).fetchone()
                changed = connection.execute(
                    "UPDATE package_uploads SET status='ready',summary_json=?,"
                    "error_code=NULL,updated_at=? "
                    "WHERE upload_id=? AND NOT (status='failed' "
                    "AND error_code='upload-cancelled')",
                    (canonical_json(summary), now(), upload_id),
                ).rowcount
                if changed != 1:
                    raise UploadCancelled("upload was cancelled")
                if row is not None and row["status"] != "ready":
                    self._record_event(connection, upload_id, "ready", row["status"], "ready")
        except Exception as exc:
            code = (
                "archive-trust-required"
                if isinstance(exc, ArchiveTrustError)
                else "storage-unavailable"
                if isinstance(exc, ArchiveStorageError)
                else "package-validation-not-confirmed"
            )
            self._failed(upload_id, code)
            raise
        return self.get(upload_id)


class UploadSink:
    def __init__(
        self, service: PackageUploads, upload_id: str, size: int, path: Path, stream: BinaryIO
    ):
        self.service, self.upload_id, self.size = service, upload_id, size
        self.path, self.stream = path, stream
        self.hash = hashlib.sha256()
        self.received = 0
        self.finished = False

    def write(self, chunk: bytes) -> None:
        self.service._check_not_cancelled(self.upload_id)
        if self.finished or self.received + len(chunk) > self.size:
            raise UploadLimit("received bytes exceed declared size")
        self.stream.write(chunk)
        self.hash.update(chunk)
        self.received += len(chunk)

    def finish(
        self,
        *,
        after_receipt_hook: Callable[[], None] | None = None,
        after_archive_hook: Callable[[], None] | None = None,
        after_publish_hook: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if self.finished or self.received != self.size:
            raise UploadConflict("upload is incomplete")
        self.stream.flush()
        os.fsync(self.stream.fileno())
        digest = self.hash.hexdigest()
        current = self.service.get(self.upload_id)
        self.service._check_not_cancelled(self.upload_id)
        if current["archive_sha256"] not in (None, digest):
            raise UploadConflict("upload ID already identifies different bytes")
        archive = self.path.with_name("archive.zip")
        if archive.exists() or archive.is_symlink():
            if _digest(archive, limit=self.size) != (self.size, digest):
                raise UploadConflict("saved archive disagrees with receipt")
        else:
            with self.service.state.transaction() as connection:
                row = connection.execute(
                    "SELECT status FROM package_uploads WHERE upload_id=?", (self.upload_id,)
                ).fetchone()
                changed = connection.execute(
                    "UPDATE package_uploads SET status='validating',archive_sha256=?,"
                    "error_code=NULL,"
                    "updated_at=? WHERE upload_id=? AND NOT (status='failed' "
                    "AND error_code='upload-cancelled')",
                    (digest, now(), self.upload_id),
                ).rowcount
                if changed != 1:
                    raise UploadCancelled("upload was cancelled")
                if row is not None and row["status"] != "validating":
                    self.service._record_event(
                        connection, self.upload_id, "validating", row["status"], "validating"
                    )
            if after_receipt_hook is not None:
                after_receipt_hook()
            self.service._check_not_cancelled(self.upload_id)
            _publish_file(self.path, archive)
        if after_archive_hook is not None:
            after_archive_hook()
        result = self.service._validate(self.upload_id, after_publish_hook=after_publish_hook)
        self.finished = True
        return result
