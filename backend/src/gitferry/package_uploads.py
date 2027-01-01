"""Durable file receipt; validating a package grants no target authority."""

from __future__ import annotations

import hashlib
import json
import os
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
    ArchiveTrustError,
    _publish_file,
    _sync_directory,
    receive_package_archive,
)
from gitferry.package_trust import archive_policy, record_archive_evidence, verify_package_trust
from gitferry.runtime import RuntimePaths
from gitferry.state_codec import canonical_json, now
from gitferry.state_store import StateStore
from gitferry.storage_capacity import (
    CapacityDemand,
    CapacityPreflightError,
    CapacityReport,
    CapacityShortfallError,
)

CapacityCheck = Callable[[Sequence[CapacityDemand], Mapping[str, Path]], CapacityReport]


class UploadConflict(PackageError):
    """Receipt identity or locally confirmed bytes disagree."""


class UploadLimit(PackageError):
    """The declared or received upload exceeds its configured bound."""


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

    def get(self, upload_id: str, *, summary: bool = True) -> dict[str, Any]:
        _identifier(upload_id)
        with self.state.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM package_uploads WHERE upload_id=?", (upload_id,)
            ).fetchone()
        if row is None:
            raise KeyError("upload not found")
        result = dict(row)
        raw = result.pop("summary_json")
        result["summary"] = json.loads(raw) if raw and summary else None
        result["package_ref"] = upload_id if result["status"] == "ready" else None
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
        return [self.get(identifier, summary=False) for identifier in ids]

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
            connection.execute(
                "UPDATE package_uploads SET status='failed',error_code=?,updated_at=? "
                "WHERE upload_id=? AND status!='ready'",
                (code, now(), upload_id),
            )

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
            with self.state.read_connection() as connection:
                row = connection.execute(
                    "SELECT archive_size FROM package_uploads WHERE upload_id=?", (upload_id,)
                ).fetchone()
            if row is not None and row[0] != archive_size:
                raise UploadConflict("upload ID already has a different declared size")
            try:
                self._check_capacity(self._receiving_capacity_demands(upload_id, archive_size))
            except (CapacityPreflightError, CapacityShortfallError):
                self.state.end_executor_session(executor.executor_id)
                raise
            with self.state.transaction() as connection:
                row = connection.execute(
                    "SELECT archive_size FROM package_uploads WHERE upload_id=?", (upload_id,)
                ).fetchone()
                if row is not None and row[0] != archive_size:
                    raise UploadConflict("upload ID already has a different declared size")
                if row is None:
                    timestamp = now()
                    connection.execute(
                        "INSERT INTO package_uploads VALUES "
                        "(?,?,'receiving',NULL,NULL,NULL,NULL,?,?)",
                        (upload_id, archive_size, timestamp, timestamp),
                    )
            directory = self._directory(upload_id)
            staging = directory / "incoming.part"
            if staging.is_symlink() or (staging.exists() and not staging.is_file()):
                raise UploadConflict("upload staging is not a regular file")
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
                    staging.unlink(missing_ok=True)
            if not sink.finished:
                self._failed(upload_id, "upload-incomplete")

    def resume(
        self, upload_id: str, *, after_publish_hook: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        with OperationExecutor(self.state, "upload-resume-" + uuid.uuid4().hex) as executor:
            try:
                return self._validate(upload_id, after_publish_hook=after_publish_hook)
            except (CapacityPreflightError, CapacityShortfallError):
                self.state.end_executor_session(executor.executor_id)
                raise

    def _validate(
        self, upload_id: str, *, after_publish_hook: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        job = self.get(upload_id)
        directory = self._directory(upload_id)
        archive = directory / "archive.zip"
        try:
            if job["archive_sha256"] is None:
                raise UploadConflict("upload incomplete; select the file and retry")
            if not archive.exists() and not archive.is_symlink():
                staging = directory / "incoming.part"
                if _digest(staging, limit=job["archive_size"]) != (
                    job["archive_size"],
                    job["archive_sha256"],
                ):
                    raise UploadConflict("upload candidate changed")
                _publish_file(staging, archive)
            if _digest(archive, limit=job["archive_size"]) != (
                job["archive_size"],
                job["archive_sha256"],
            ):
                raise UploadConflict("confirmed upload bytes changed")
            root = self.paths.package_directory
            if root.is_symlink() or not root.is_dir():
                raise UploadConflict("package storage is unavailable")
            destination = root / upload_id

            def remember(
                artifact: PackageArtifact, evidence: ArchiveEvidence | None = None
            ) -> None:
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

                        self._check_capacity(
                            [
                                CapacityDemand(
                                    "work",
                                    "archive-proof-expansion",
                                    directory,
                                    int(job["archive_size"]),
                                )
                            ]
                        )
                        with tempfile.TemporaryDirectory(
                            prefix="archive-proof-", dir=directory
                        ) as work:
                            receive_package_archive(
                                archive,
                                Path(work) / "verified",
                                max_bytes=self.max_bytes,
                                policy=archive_policy(self.state),
                                before_trusted_publish=adopt,
                            )
            else:
                self._check_capacity(
                    [
                        CapacityDemand(
                            "package",
                            "package-expansion",
                            root,
                            int(job["archive_size"]),
                        )
                    ]
                )
                artifact = receive_package_archive(
                    archive,
                    destination,
                    max_bytes=self.max_bytes,
                    before_publish=None if self.require_trust else remember,
                    policy=archive_policy(self.state) if self.require_trust else None,
                    before_trusted_publish=remember if self.require_trust else None,
                )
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
                connection.execute(
                    "UPDATE package_uploads SET status='ready',summary_json=?,"
                    "error_code=NULL,updated_at=? "
                    "WHERE upload_id=?",
                    (canonical_json(summary), now(), upload_id),
                )
        except Exception as exc:
            code = (
                "archive-trust-required"
                if isinstance(exc, ArchiveTrustError)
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
        if self.finished or self.received + len(chunk) > self.size:
            raise UploadLimit("received bytes exceed declared size")
        self.stream.write(chunk)
        self.hash.update(chunk)
        self.received += len(chunk)

    def finish(
        self,
        *,
        after_archive_hook: Callable[[], None] | None = None,
        after_publish_hook: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if self.finished or self.received != self.size:
            raise UploadConflict("upload is incomplete")
        self.stream.flush()
        os.fsync(self.stream.fileno())
        digest = self.hash.hexdigest()
        current = self.service.get(self.upload_id)
        if current["archive_sha256"] not in (None, digest):
            raise UploadConflict("upload ID already identifies different bytes")
        archive = self.path.with_name("archive.zip")
        if archive.exists() or archive.is_symlink():
            if _digest(archive, limit=self.size) != (self.size, digest):
                raise UploadConflict("saved archive disagrees with receipt")
        else:
            with self.service.state.transaction() as connection:
                connection.execute(
                    "UPDATE package_uploads SET status='validating',archive_sha256=?,"
                    "error_code=NULL,"
                    "updated_at=? WHERE upload_id=?",
                    (digest, now(), self.upload_id),
                )
            _publish_file(self.path, archive)
        if after_archive_hook is not None:
            after_archive_hook()
        result = self.service._validate(self.upload_id, after_publish_hook=after_publish_hook)
        self.finished = True
        return result
