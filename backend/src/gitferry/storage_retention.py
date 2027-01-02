"""Conservative cleanup of owned upload parts and redundant archive copies."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gitferry.application_package import inspect_package
from gitferry.connection_profiles import _identifier
from gitferry.operations import acquire_writer_lock, release_writer_lock
from gitferry.package_trust import verify_package_trust
from gitferry.package_uploads import INCOMING_PART_NAME, PackageUploads, UploadConflict
from gitferry.runtime import RuntimeStorageError, validate_data_mount
from gitferry.state_codec import now


class StorageRetention:
    def __init__(self, uploads: PackageUploads, *, incomplete_ttl: timedelta = timedelta(days=1)):
        if incomplete_ttl <= timedelta(0) or incomplete_ttl > timedelta(days=365):
            raise ValueError("incomplete upload retention must be between one second and one year")
        self.uploads = uploads
        self.incomplete_ttl = incomplete_ttl

    def release_ready_archive(self, upload_id: str) -> dict[str, Any]:
        """Release one old redundant ZIP after rechecking the retained package and receipt."""
        _identifier(upload_id)
        service = self.uploads
        cutoff = (datetime.now(UTC) - self.incomplete_ttl).isoformat(timespec="microseconds")
        lock_descriptor = acquire_writer_lock(service.state)
        try:
            validate_data_mount(service.paths)
            directory = service.paths.work_directory / ".uploads" / upload_id
            validate_data_mount(service.paths, directory)
            with service.state.read_connection() as connection:
                row = connection.execute(
                    "SELECT u.archive_sha256,u.archive_size,u.staging_token,u.staging_db_device,"
                    "u.staging_db_inode,receipt.digest_sha256 AS package_digest,"
                    "release.archive_sha256 AS release_digest,release.released_at "
                    "FROM package_uploads u "
                    "JOIN package_receipts receipt ON receipt.package_ref=u.upload_id "
                    "AND receipt.digest_sha256=u.package_digest "
                    "LEFT JOIN upload_archive_releases release ON release.upload_id=u.upload_id "
                    "WHERE u.upload_id=? AND u.status='ready' "
                    "AND (u.updated_at < ? OR release.upload_id IS NOT NULL)",
                    (upload_id, cutoff),
                ).fetchone()
                if row is None:
                    return {"status": "blocked", "reason": "archive-not-eligible"}
                if (
                    connection.execute(
                        "SELECT 1 FROM operations WHERE status IN "
                        "('executing','outcome_unknown','conflict','blocked_parent') LIMIT 1"
                    ).fetchone()
                    or connection.execute(
                        "SELECT 1 FROM transfer_plans WHERE status!='confirmed' "
                        "AND json_extract(document_json,'$.inventory.request.package_ref')=? "
                        "LIMIT 1",
                        (upload_id,),
                    ).fetchone()
                ):
                    return {"status": "blocked", "reason": "recovery-evidence-protected"}
                artifact = inspect_package(service.paths.package_directory / upload_id)
                if artifact.digest_sha256 != row["package_digest"]:
                    raise UploadConflict("retained package no longer matches its receipt")
                verify_package_trust(service.state, connection, upload_id, artifact)
            with (
                self._private_directory_fd(service.paths.work_directory) as work_fd,
                self._private_directory_fd(".uploads", dir_fd=work_fd) as uploads_fd,
                self._private_directory_fd(upload_id, dir_fd=uploads_fd) as directory_fd,
            ):
                return self._release_verified_archive(upload_id, row, directory_fd)
        finally:
            release_writer_lock(lock_descriptor)

    def _release_verified_archive(
        self, upload_id: str, receipt: sqlite3.Row, directory_fd: int
    ) -> dict[str, Any]:
        service = self.uploads
        identity = (receipt["staging_db_device"], receipt["staging_db_inode"])
        marker = service._read_staging_marker_at(directory_fd)
        if (
            receipt["staging_token"] is None
            or identity != service._database_identity()
            or marker is None
            or marker[0] != (receipt["staging_token"], *identity)
        ):
            raise UploadConflict("owned upload archive could not be verified")
        expected = receipt["archive_sha256"]
        if receipt["release_digest"] not in (None, expected):
            raise UploadConflict("archive bytes differ from the recorded release")
        archive = self._stat_at(directory_fd, "archive.zip")
        if archive is None:
            if receipt["release_digest"] is None:
                raise UploadConflict("verified upload archive is missing")
        else:
            self._verify_owned_archive(directory_fd, archive, receipt["archive_size"], expected)
            with service.state.transaction() as connection:
                connection.execute(
                    "INSERT INTO upload_archive_releases(upload_id,archive_sha256,requested_at) "
                    "VALUES (?,?,?) ON CONFLICT(upload_id) DO NOTHING",
                    (upload_id, expected, now()),
                )
            if not self._same_archive(self._stat_at(directory_fd, "archive.zip"), archive):
                raise UploadConflict("owned upload archive changed before release")
            os.unlink("archive.zip", dir_fd=directory_fd)
        os.fsync(directory_fd)
        with service.state.transaction() as connection:
            connection.execute(
                "UPDATE upload_archive_releases SET released_at=? "
                "WHERE upload_id=? AND archive_sha256=? AND released_at IS NULL",
                (now(), upload_id, expected),
            )
        return {
            "status": "released",
            "upload_id": upload_id,
            "removed_archive_bytes": receipt["archive_size"] if archive is not None else 0,
        }

    @classmethod
    def _verify_owned_archive(
        cls, directory_fd: int, expected: os.stat_result, size: int, digest: str
    ) -> None:
        if (
            not stat.S_ISREG(expected.st_mode)
            or expected.st_uid != os.geteuid()
            or expected.st_mode & 0o077
            or expected.st_nlink != 1
            or expected.st_size != size
        ):
            raise UploadConflict("upload archive ownership or size is unproven")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open("archive.zip", flags, dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as stream:
            if not cls._same_archive(os.fstat(stream.fileno()), expected):
                raise UploadConflict("owned upload archive changed before verification")
            observed = hashlib.file_digest(stream, "sha256").hexdigest()
            if not cls._same_archive(os.fstat(stream.fileno()), expected) or observed != digest:
                raise UploadConflict("owned upload archive changed during verification")
        if not cls._same_archive(cls._stat_at(directory_fd, "archive.zip"), expected):
            raise UploadConflict("owned upload archive changed before deletion")

    @staticmethod
    def _same_archive(observed: os.stat_result | None, expected: os.stat_result) -> bool:
        return observed is not None and all(
            getattr(observed, attribute) == getattr(expected, attribute)
            for attribute in (
                "st_dev",
                "st_ino",
                "st_mode",
                "st_uid",
                "st_nlink",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
            )
        )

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
                        "FROM package_uploads WHERE updated_at < ? AND (status='receiving' OR "
                        "(status='failed' AND error_code='upload-cancelled' AND NOT EXISTS ("
                        "SELECT 1 FROM package_upload_events ev "
                        "WHERE ev.upload_id=package_uploads.upload_id "
                        "AND ev.action='staging_expired' "
                        "AND ev.occurred_at=package_uploads.updated_at))) "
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
                        with service.state.transaction() as connection:
                            current = connection.execute(
                                "SELECT status,error_code,updated_at,archive_sha256,package_digest,"
                                "summary_json FROM package_uploads WHERE upload_id=? "
                                "AND staging_token=? AND staging_db_device=? "
                                "AND staging_db_inode=?",
                                (upload_id, token, *stored_identity),
                            ).fetchone()
                            if (
                                current is None
                                or current["updated_at"] >= cutoff
                                or current["archive_sha256"] is not None
                                or current["package_digest"] is not None
                                or current["summary_json"] is not None
                                or (
                                    current["status"] != "receiving"
                                    and current["error_code"] != "upload-cancelled"
                                )
                            ):
                                failures.append({"upload_id": upload_id, "reason": "state-changed"})
                                continue
                            if part_metadata is not None:
                                os.unlink(INCOMING_PART_NAME, dir_fd=directory_fd)
                            os.fsync(directory_fd)
                            expired_at = now()
                            cancelled = current["error_code"] == "upload-cancelled"
                            connection.execute(
                                "UPDATE package_uploads SET status='failed',error_code=?,"
                                "updated_at=? WHERE upload_id=?",
                                (
                                    "upload-cancelled" if cancelled else "upload-staging-expired",
                                    expired_at,
                                    upload_id,
                                ),
                            )
                            service._record_event(
                                connection,
                                upload_id,
                                "staging_expired",
                                "cancelled" if cancelled else "receiving",
                                "cancelled" if cancelled else "failed",
                                expired_at,
                            )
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
