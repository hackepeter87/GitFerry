"""Durable source-export commands and immutable, streamed download artifacts."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, BinaryIO

from gitferry.application_package import PackageArtifact, _digest, inspect_package
from gitferry.connection_probe import LocalReferences
from gitferry.gitea_bundles import GitStorageUnavailable
from gitferry.operations import OperationExecutor
from gitferry.package_archive import (
    ArchiveTrustError,
    _publish_file,
    estimate_package_archive_bytes,
    write_package_archive,
)
from gitferry.package_trust import configured_signing_key
from gitferry.runtime import RuntimePaths, RuntimeStorageError, validate_data_mount
from gitferry.source_exports import SourceExportCancelled, SourceExportConflict, SourceExports
from gitferry.state_codec import now
from gitferry.state_store import StateStore
from gitferry.storage_capacity import (
    CapacityCheck,
    CapacityDemand,
    CapacityPreflightError,
    CapacityShortfallError,
)
from gitferry.transport_envelope import key_id


class SourceExportJobs:
    def __init__(
        self,
        state: StateStore,
        paths: RuntimePaths,
        references: LocalReferences | None = None,
        *,
        require_signing: bool = False,
        capacity_check: CapacityCheck | None = None,
    ):
        self.state, self.paths = state, paths
        self.require_signing = require_signing
        self.capacity_check = capacity_check
        self.exports = SourceExports(
            state,
            paths,
            references,
            require_transport_trust=require_signing,
            capacity_check=capacity_check,
            check_cancellation=self._check_cancellation,
        )

    def _check_cancellation(self, export_id: str) -> None:
        with self.state.read_connection() as connection:
            row = connection.execute(
                "SELECT cancel_requested FROM source_export_deliveries WHERE export_id=?",
                (export_id,),
            ).fetchone()
        if row is not None and row["cancel_requested"]:
            raise SourceExportCancelled()

    @staticmethod
    def _finish_cancelled(
        connection: sqlite3.Connection, export_id: str, error_code: str | None = None
    ) -> None:
        timestamp = now()
        # Preserve a crash-left candidate digest for publication recovery.
        connection.execute(
            "UPDATE source_exports SET status='prepared',updated_at=? "
            "WHERE export_id=? AND status='capturing'",
            (timestamp, export_id),
        )
        connection.execute(
            "UPDATE source_export_deliveries SET status='cancelled',error_code=?,updated_at=? "
            "WHERE export_id=?",
            (error_code, timestamp, export_id),
        )
        connection.execute(
            "INSERT INTO source_export_events(export_id,action,created_at) "
            "VALUES (?,'cancelled',?)",
            (export_id, timestamp),
        )

    def _check_archive_capacity(
        self, directory: Path, artifact: PackageArtifact, *, signing: bool
    ) -> None:
        if self.capacity_check is None:
            return
        expected_bytes = estimate_package_archive_bytes(artifact, signing=signing)
        demand = CapacityDemand("work", "outbound-package-archive", directory, expected_bytes)
        report = self.capacity_check((demand,), {"work": self.paths.work_directory})
        if not report.fits:
            raise CapacityShortfallError(report)

    def _verify_archive_candidate(self, path: Path, candidate: sqlite3.Row) -> tuple[int, str]:
        if self.require_signing and candidate["signer_key_id"] is None:
            raise ArchiveTrustError("legacy download requires a new signed export")
        digest, size = candidate["candidate_digest"], candidate["archive_size"]
        if digest is None or size is None or _digest(path, limit=size) != (size, digest):
            raise SourceExportConflict("saved archive lacks matching local evidence")
        return size, digest

    def get(self, export_id: str) -> dict[str, Any]:
        capture = self.exports.get(export_id)
        with self.state.read_connection() as connection:
            delivery = connection.execute(
                "SELECT * FROM source_export_deliveries WHERE export_id=?", (export_id,)
            ).fetchone()
        return {
            **capture,
            "capture_status": capture["status"],
            "status": delivery["status"] if delivery else "prepared",
            "cancel_requested": bool(delivery and delivery["cancel_requested"]),
            "publish_started": bool(delivery and delivery["publish_started"]),
            "archive_sha256": delivery["archive_sha256"] if delivery else None,
            "archive_size": delivery["archive_size"] if delivery else None,
            "signer_key_id": delivery["signer_key_id"] if delivery else None,
            "error_code": delivery["error_code"] if delivery else capture["error_code"],
            "updated_at": delivery["updated_at"] if delivery else capture["updated_at"],
        }

    def recipients(self) -> list[dict[str, Any]]:
        with self.state.read_connection() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT instance_key,display_name,installation_marker FROM instances "
                    "ORDER BY display_name,instance_key"
                )
            ]

    def list(self) -> list[dict[str, Any]]:
        return [self.get(item["export_id"]) for item in self.exports.list()]

    def create(self, export_id: str, request: Mapping[str, Any]) -> dict[str, Any]:
        # A crash between prepare and queue leaves visible unqueued intent, never
        # an implicitly authorized background task. Repeating this ID is safe.
        self.exports.prepare(request, export_id=export_id)
        return self.queue(export_id, resume=False)

    def queue(self, export_id: str, *, resume: bool = True) -> dict[str, Any]:
        capture = self.exports.get(export_id)
        if capture["status"] != "captured":
            self.exports._check_local(export_id)
        with self.state.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM source_export_deliveries WHERE export_id=?", (export_id,)
            ).fetchone()
            if row is None:
                timestamp = now()
                connection.execute(
                    "INSERT INTO source_export_deliveries (export_id,status,created_at,updated_at) "
                    "VALUES (?,'queued',?,?)",
                    (export_id, timestamp, timestamp),
                )
            elif resume and row["status"] in ("failed", "cancelled"):
                timestamp = now()
                connection.execute(
                    "UPDATE source_export_deliveries SET status='queued',error_code=NULL,"
                    "cancel_requested=0,publish_started=0,updated_at=? WHERE export_id=?",
                    (timestamp, export_id),
                )
                if row["status"] == "cancelled":
                    connection.execute(
                        "INSERT INTO source_export_events(export_id,action,created_at) "
                        "VALUES (?,'resumed',?)",
                        (export_id, timestamp),
                    )
        return self.get(export_id)

    def cancel(self, export_id: str) -> dict[str, Any]:
        capture = self.exports.get(export_id)
        with self.state.transaction() as connection:
            row = connection.execute(
                "SELECT status,cancel_requested,publish_started FROM source_export_deliveries "
                "WHERE export_id=?",
                (export_id,),
            ).fetchone()
            timestamp = now()
            if row is None:
                if capture["status"] == "capturing":
                    raise SourceExportConflict("the standalone source process owns this capture")
                status = "cancelled"
                connection.execute(
                    "INSERT INTO source_export_deliveries "
                    "(export_id,status,cancel_requested,created_at,updated_at) "
                    "VALUES (?,'cancelled',1,?,?)",
                    (export_id, timestamp, timestamp),
                )
            elif (
                row["status"] in ("queued", "running")
                and not row["cancel_requested"]
                and not row["publish_started"]
            ):
                status = "cancelled" if row["status"] == "queued" else "running"
                connection.execute(
                    "UPDATE source_export_deliveries SET status=?,cancel_requested=1,"
                    "updated_at=? WHERE export_id=?",
                    (status, timestamp, export_id),
                )
            else:
                status = None
            if status is not None:
                action = "cancelled" if status == "cancelled" else "cancel_requested"
                connection.execute(
                    "INSERT INTO source_export_events(export_id,action,created_at) VALUES (?,?,?)",
                    (export_id, action, timestamp),
                )
        return self.get(export_id)

    def _directory(self, export_id: str, *, create: bool) -> Path:
        # Dot-prefixed namespace cannot collide with a CLI export identifier.
        root = self.paths.work_directory
        validate_data_mount(self.paths)
        self.exports._root(root)
        for part in (".downloads", export_id):
            root = root / part
            if root.is_symlink() or (root.exists() and not root.is_dir()):
                raise SourceExportConflict("download storage is not an owned directory")
            if create:
                root.mkdir(mode=0o700, exist_ok=True)
            if root.is_dir():
                validate_data_mount(self.paths, root)
        return root

    def run_next(
        self, *, after_publish_hook: Callable[[], None] | None = None
    ) -> dict[str, Any] | None:
        # The same lock excludes CLI capture and Gitea writes throughout capture,
        # packaging and confirmation. There is no long SQLite write transaction.
        with self.state.read_connection() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM source_export_deliveries "
                    "WHERE status IN ('queued','running') LIMIT 1"
                ).fetchone()
                is None
            ):
                return None
        with OperationExecutor(self.state, "export-job-" + uuid.uuid4().hex):
            with self.state.transaction() as connection:
                row = connection.execute(
                    "SELECT export_id FROM source_export_deliveries "
                    "WHERE status IN ('queued','running') ORDER BY created_at,export_id LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                export_id = str(row[0])
                connection.execute(
                    "UPDATE source_export_deliveries SET status='running',error_code=NULL,"
                    "updated_at=? WHERE export_id=?",
                    (now(), export_id),
                )
            unpublished: Path | None = None
            try:
                self._check_cancellation(export_id)
                directory = self._directory(export_id, create=True)
                archive = directory / "package.zip"
                with self.state.read_connection() as connection:
                    candidate = connection.execute(
                        "SELECT candidate_digest,archive_size,signer_key_id,publish_started "
                        "FROM source_export_deliveries WHERE export_id=?",
                        (export_id,),
                    ).fetchone()
                staging = directory / "candidate.zip"
                signing_key = (
                    configured_signing_key()
                    if self.require_signing
                    and not archive.exists()
                    and not candidate["publish_started"]
                    else None
                )
                self.exports._run_owned(export_id)
                self._check_cancellation(export_id)
                if archive.exists() or archive.is_symlink():
                    size, digest = self._verify_archive_candidate(archive, candidate)
                elif candidate["publish_started"]:
                    size, digest = self._verify_archive_candidate(staging, candidate)
                    _publish_file(staging, archive)
                else:
                    # Only fixed, application-owned staging paths are disposable.
                    for leftover in [staging, *directory.glob(".candidate.zip.*.part")]:
                        if leftover.is_symlink() or (leftover.exists() and not leftover.is_file()):
                            raise SourceExportConflict("download staging is not a regular file")
                        leftover.unlink(missing_ok=True)
                    if self.require_signing and signing_key is None:
                        raise ArchiveTrustError("published archive disappeared during signing")
                    artifact = inspect_package(self.paths.package_directory / export_id)
                    self._check_archive_capacity(
                        directory, artifact, signing=signing_key is not None
                    )
                    write_package_archive(
                        self.paths.package_directory / export_id,
                        staging,
                        signing_key=signing_key,
                        artifact=artifact,
                    )
                    unpublished = staging
                    size, digest = _digest(staging)
                    signer = key_id(signing_key.public_key()) if signing_key is not None else None
                    with self.state.transaction() as connection:
                        changed = connection.execute(
                            "UPDATE source_export_deliveries SET candidate_digest=?,archive_size=?,"
                            "signer_key_id=?,publish_started=1,updated_at=? "
                            "WHERE export_id=? AND cancel_requested=0",
                            (digest, size, signer, now(), export_id),
                        ).rowcount
                        if not changed:
                            raise SourceExportCancelled()
                    _publish_file(staging, archive)
                if after_publish_hook is not None:
                    after_publish_hook()
                with self.state.transaction() as connection:
                    changed = connection.execute(
                        "UPDATE source_export_deliveries SET status='ready',archive_sha256=?,"
                        "archive_size=?,cancel_requested=0,publish_started=0,updated_at=? "
                        "WHERE export_id=? AND cancel_requested=0",
                        (digest, size, now(), export_id),
                    ).rowcount
                    if not changed:
                        self._finish_cancelled(connection, export_id)
            except SourceExportCancelled:
                cleanup_error = None
                if unpublished is not None:
                    try:
                        unpublished.unlink(missing_ok=True)
                    except OSError:
                        cleanup_error = "export-storage-unavailable"
                with self.state.transaction() as connection:
                    self._finish_cancelled(connection, export_id, cleanup_error)
            except Exception as exc:
                code = "export-delivery-not-confirmed"
                if isinstance(exc, ArchiveTrustError):
                    code = "export-signing-unavailable"
                elif isinstance(exc, CapacityShortfallError):
                    code = "export-storage-insufficient"
                elif isinstance(exc, (CapacityPreflightError, RuntimeStorageError)):
                    code = "export-storage-unavailable"
                elif isinstance(exc, GitStorageUnavailable):
                    code = "export-git-storage-failed"
                with self.state.transaction() as connection:
                    changed = connection.execute(
                        "UPDATE source_export_deliveries SET status='failed',"
                        "error_code=?,publish_started=0,updated_at=? "
                        "WHERE export_id=? AND cancel_requested=0",
                        (code, now(), export_id),
                    ).rowcount
                    if not changed:
                        self._finish_cancelled(connection, export_id, code)
        return self.get(export_id)

    def open_download(self, export_id: str) -> tuple[BinaryIO, dict[str, Any]]:
        job = self.get(export_id)
        if job["status"] != "ready":
            raise SourceExportConflict("export download is not ready")
        if self.require_signing and job["signer_key_id"] is None:
            raise SourceExportConflict("legacy download requires a new signed export")
        archive = self._directory(export_id, create=False) / "package.zip"
        descriptor = os.open(
            archive, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        stream = os.fdopen(descriptor, "rb")
        try:
            details = os.fstat(stream.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_size != job["archive_size"]:
                raise SourceExportConflict("confirmed download size changed")
            digest = hashlib.sha256()
            read = 0
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                read += len(chunk)
                if read > job["archive_size"]:
                    raise SourceExportConflict("confirmed download grew")
                digest.update(chunk)
            if read != job["archive_size"] or digest.hexdigest() != job["archive_sha256"]:
                raise SourceExportConflict("confirmed download bytes changed")
            stream.seek(0)
            return stream, job
        except BaseException:
            stream.close()
            raise
