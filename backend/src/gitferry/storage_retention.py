"""Conservative cleanup of expired, unconfirmed package upload parts."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gitferry.operations import acquire_writer_lock, release_writer_lock
from gitferry.package_uploads import INCOMING_PART_NAME, PackageUploads, UploadConflict
from gitferry.runtime import RuntimeStorageError, validate_data_mount
from gitferry.state_codec import now


class StorageRetention:
    def __init__(self, uploads: PackageUploads, *, incomplete_ttl: timedelta = timedelta(days=1)):
        if incomplete_ttl <= timedelta(0) or incomplete_ttl > timedelta(days=365):
            raise ValueError("incomplete upload retention must be between one second and one year")
        self.uploads = uploads
        self.incomplete_ttl = incomplete_ttl

    def cleanup_expired_incomplete_uploads(self) -> dict[str, Any]:
        """Remove only a stale part whose DB token matches its private marker."""
        service = self.uploads
        cutoff = (datetime.now(UTC) - self.incomplete_ttl).isoformat(timespec="microseconds")
        removed: list[str] = []
        failures: list[dict[str, str]] = []
        protected = 0
        lock_descriptor = acquire_writer_lock(service.state)
        try:
            validate_data_mount(service.paths)
            with service.state.read_connection() as connection:
                rows = list(
                    connection.execute(
                        "SELECT upload_id,staging_token,staging_db_device,staging_db_inode,"
                        "archive_sha256,package_digest,summary_json,"
                        "EXISTS(SELECT 1 FROM transport_archive_evidence e "
                        "WHERE e.package_ref=package_uploads.upload_id) AS has_evidence,"
                        "EXISTS(SELECT 1 FROM package_receipts r "
                        "WHERE r.package_ref=package_uploads.upload_id) AS has_receipt "
                        "FROM package_uploads WHERE status='receiving' AND updated_at < ? "
                        "ORDER BY upload_id",
                        (cutoff,),
                    )
                )
            database_identity = service._database_identity()
            for row in rows:
                upload_id = str(row["upload_id"])
                token = row["staging_token"]
                directory = service.paths.work_directory / ".uploads" / upload_id
                try:
                    validate_data_mount(service.paths, directory)
                    with (
                        self._private_directory_fd(service.paths.work_directory) as work_fd,
                        self._private_directory_fd(".uploads", dir_fd=work_fd) as uploads_fd,
                        self._private_directory_fd(upload_id, dir_fd=uploads_fd) as directory_fd,
                    ):
                        if (
                            self._exists_at(directory_fd, "archive.zip")
                            or row["archive_sha256"] is not None
                            or row["package_digest"] is not None
                            or row["summary_json"] is not None
                            or row["has_evidence"]
                            or row["has_receipt"]
                        ):
                            protected += 1
                            continue
                        if (
                            token is None
                            or not isinstance(token, str)
                            or len(token) != 64
                            or any(character not in "0123456789abcdef" for character in token)
                        ):
                            failures.append(
                                {"upload_id": upload_id, "reason": "ownership-unproven"}
                            )
                            continue
                        stored_identity = (row["staging_db_device"], row["staging_db_inode"])
                        if stored_identity != database_identity:
                            failures.append(
                                {"upload_id": upload_id, "reason": "ownership-unproven"}
                            )
                            continue
                        marker_record = service._read_staging_marker_at(directory_fd)
                        if marker_record is None:
                            failures.append(
                                {"upload_id": upload_id, "reason": "ownership-unproven"}
                            )
                            continue
                        marker_token, marker_identity = marker_record
                        if marker_token != (token, *stored_identity):
                            failures.append(
                                {"upload_id": upload_id, "reason": "ownership-unproven"}
                            )
                            continue
                        part_metadata = self._stat_at(directory_fd, INCOMING_PART_NAME)
                        if part_metadata is not None and (
                            not stat.S_ISREG(part_metadata.st_mode)
                            or part_metadata.st_uid != os.geteuid()
                            or part_metadata.st_mode & 0o077
                            or part_metadata.st_nlink != 1
                        ):
                            failures.append({"upload_id": upload_id, "reason": "part-unavailable"})
                            continue
                        if part_metadata is not None:
                            os.unlink(INCOMING_PART_NAME, dir_fd=directory_fd)
                        os.fsync(directory_fd)
                        with service.state.transaction() as connection:
                            changed = connection.execute(
                                "UPDATE package_uploads SET status='failed',"
                                "error_code='upload-staging-expired',updated_at=? "
                                "WHERE upload_id=? AND status='receiving' AND staging_token=? "
                                "AND staging_db_device=? AND staging_db_inode=? "
                                "AND archive_sha256 IS NULL AND package_digest IS NULL "
                                "AND summary_json IS NULL",
                                (now(), upload_id, token, *stored_identity),
                            ).rowcount
                        if changed != 1:
                            failures.append({"upload_id": upload_id, "reason": "state-changed"})
                            continue
                        marker_metadata = self._stat_at(directory_fd, ".incoming.owner")
                        if (
                            marker_metadata is not None
                            and (
                                marker_metadata.st_dev,
                                marker_metadata.st_ino,
                            )
                            == marker_identity
                        ):
                            os.unlink(".incoming.owner", dir_fd=directory_fd)
                            os.fsync(directory_fd)
                        elif marker_metadata is not None:
                            failures.append(
                                {"upload_id": upload_id, "reason": "ownership-unproven"}
                            )
                            continue
                        removed.append(upload_id)
                except UploadConflict:
                    failures.append({"upload_id": upload_id, "reason": "ownership-unproven"})
                except (OSError, RuntimeStorageError):
                    failures.append({"upload_id": upload_id, "reason": "cleanup-failed"})
        finally:
            release_writer_lock(lock_descriptor)
        return {
            "expired_candidates": len(rows),
            "removed": removed,
            "protected": protected,
            "failures": failures,
        }

    @staticmethod
    @contextmanager
    def _private_directory_fd(path: Path | str, *, dir_fd: int | None = None) -> Iterator[int]:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, dir_fd=dir_fd)
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077
            ):
                raise OSError("managed storage directory ownership is unavailable")
            yield descriptor
        finally:
            os.close(descriptor)

    @staticmethod
    def _stat_at(directory_fd: int, name: str) -> os.stat_result | None:
        try:
            return os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    @classmethod
    def _exists_at(cls, directory_fd: int, name: str) -> bool:
        return cls._stat_at(directory_fd, name) is not None
