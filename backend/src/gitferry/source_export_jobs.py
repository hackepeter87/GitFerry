"""Durable source-export commands and immutable, streamed download artifacts."""

from __future__ import annotations

import hashlib
import os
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
from gitferry.source_exports import SourceExportConflict, SourceExports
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
        return self.queue(export_id)

    def queue(self, export_id: str) -> dict[str, Any]:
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
            elif row["status"] == "failed":
                connection.execute(
                    "UPDATE source_export_deliveries SET status='queued',error_code=NULL,"
                    "updated_at=? WHERE export_id=?",
                    (now(), export_id),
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
            try:
                directory = self._directory(export_id, create=True)
                archive = directory / "package.zip"
                signing_key = (
                    configured_signing_key()
                    if self.require_signing and not archive.exists()
                    else None
                )
                self.exports._run_owned(export_id)
                with self.state.read_connection() as connection:
                    candidate = connection.execute(
                        "SELECT candidate_digest,archive_size,signer_key_id "
                        "FROM source_export_deliveries WHERE export_id=?",
                        (export_id,),
                    ).fetchone()
                if archive.exists() or archive.is_symlink():
                    if self.require_signing and candidate[2] is None:
                        raise ArchiveTrustError("legacy download requires a new signed export")
                    if candidate[0] is None or candidate[1] is None:
                        raise SourceExportConflict("published archive lacks local evidence")
                    size, digest = _digest(archive, limit=candidate[1])
                    if (digest, size) != (candidate[0], candidate[1]):
                        raise SourceExportConflict(
                            "published archive lacks matching local evidence"
                        )
                else:
                    staging = directory / "candidate.zip"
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
                    size, digest = _digest(staging)
                    signer = key_id(signing_key.public_key()) if signing_key is not None else None
                    with self.state.transaction() as connection:
                        connection.execute(
                            "UPDATE source_export_deliveries SET candidate_digest=?,archive_size=?,"
                            "signer_key_id=?,updated_at=? WHERE export_id=?",
                            (digest, size, signer, now(), export_id),
                        )
                    _publish_file(staging, archive)
                if after_publish_hook is not None:
                    after_publish_hook()
                with self.state.transaction() as connection:
                    connection.execute(
                        "UPDATE source_export_deliveries SET status='ready',archive_sha256=?,"
                        "archive_size=?,updated_at=? WHERE export_id=?",
                        (digest, size, now(), export_id),
                    )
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
                    connection.execute(
                        "UPDATE source_export_deliveries SET status='failed',"
                        "error_code=?,updated_at=? WHERE export_id=?",
                        (code, now(), export_id),
                    )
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
