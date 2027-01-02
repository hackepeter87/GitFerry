"""Durable, read-only source capture into an application-owned portable package."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import ssl
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gitferry.application_package import (
    PackageArtifact,
    PackageError,
    inspect_package,
    load_package_metadata,
    write_package,
)
from gitferry.asset_return import (
    build_asset_returns,
    download_asset_member,
    native_assets,
    selected_asset_kinds,
)
from gitferry.connection_probe import ConnectionUnavailable, LocalReferences, probe_connection
from gitferry.connection_profiles import ProfileConflict, ProfileService, _identifier
from gitferry.content_inventory import InventoryDocument, InventoryError, export_classes
from gitferry.gitea_bundles import GiteaBundleError, GiteaBundlePusher, GitStorageUnavailable
from gitferry.gitea_provisioning import ProvisioningTargetConflict, _repository_segments
from gitferry.inventory_jobs import InventoryJobs
from gitferry.label_assignment_return import build_assignment_returns, issue_origin_id
from gitferry.label_return import build_label_return, forward_selects_labels
from gitferry.metadata_return import build_metadata_return
from gitferry.operations import OperationExecutor
from gitferry.package_archive import _rename_noreplace, _sync_directory
from gitferry.provisioning import BundleIntent
from gitferry.release_return import build_release_returns, forward_selects_releases
from gitferry.runtime import (
    RuntimePaths,
    RuntimeStorageError,
    refuse_mounted_subtree,
    validate_data_mount,
)
from gitferry.source_catalog import _SourceReferences
from gitferry.source_export_state import record_source_capture
from gitferry.source_package import build_return_package, build_source_documents
from gitferry.source_snapshot import SourceSnapshotError, capture_source
from gitferry.state_codec import canonical_json, now, origin_id
from gitferry.state_store import StateStore
from gitferry.storage_capacity import (
    CapacityCheck,
    CapacityDemand,
    CapacityPreflightError,
    CapacityShortfallError,
)
from gitferry.transport import ManifestConflict, write_transport


class SourceExportConflict(RuntimeError):
    """Local intent, source observation or immutable capture needs review."""


class SourceExportCancelled(RuntimeError):
    """The operator requested a stop at a safe source export boundary."""


class _Selection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    repository: Annotated[str, Field(min_length=3, max_length=256)]
    global_id: Annotated[str, Field(pattern=r"^[1-9][0-9]*$", max_length=128)]


class _Request(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: Literal[1, 2, 3, 4, 5, 6]
    mode: Literal["first-import", "return"] = "first-import"
    forward_package_id: str | None = None
    forward_package_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    inventory_id: str | None = None
    inventory_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    source_instance_key: str
    source_profile_revision: Annotated[int, Field(gt=0)]
    recipient_instance_key: str
    repositories: list[_Selection] = Field(min_length=1, max_length=128)
    include_metadata: bool
    include_members: bool
    include_lfs: bool = False
    include_wiki: bool = False
    include_labels: bool = False
    include_attachments: bool = False
    include_releases: bool = False
    include_release_assets: bool = False


def parse_export_request(value: Mapping[str, Any]) -> dict[str, Any]:
    try:
        request = _Request.model_validate(value).model_dump()
        if type(value.get("version")) is not int:
            raise ValueError("version must be an integer")
        if request["version"] in (5, 6):
            if request["mode"] != "return":
                raise ValueError("versions five and six are reserved for return packages")
            _identifier(request["forward_package_id"])
            if request["forward_package_digest"] is None:
                raise ValueError("return export requires the forward package digest")
            if request["version"] == 6 and (
                request["inventory_id"] is not None or request["inventory_digest"] is not None
            ):
                raise ValueError("joint return uses the forward receipt rather than an inventory")
            if request["include_metadata"] != (request["version"] == 6) or any(
                request[key]
                for key in (
                    "include_members",
                    "include_lfs",
                    "include_wiki",
                    "include_labels",
                    "include_attachments",
                    "include_releases",
                    "include_release_assets",
                )
            ):
                raise ValueError("return selection does not match the supported package version")
        elif request["mode"] != "first-import":
            raise ValueError("return mode requires version five or six")
        if request["version"] < 5:
            # Preserve the byte- and shape-compatible v1-v4 request contract.
            # Return-only fields were introduced with application package v5 and
            # must not leak into normalized legacy requests through model defaults.
            del request["mode"]
            del request["forward_package_id"]
            del request["forward_package_digest"]
        if request["version"] < 3:
            if "include_lfs" in value or "include_wiki" in value:
                raise ValueError("legacy requests cannot select native payloads")
            del request["include_lfs"], request["include_wiki"]
        elif request["version"] == 3 and not (request["include_lfs"] or request["include_wiki"]):
            raise ValueError("version three requires a selected native payload class")
        if request["version"] < 4:
            extra = (
                "include_labels",
                "include_attachments",
                "include_releases",
                "include_release_assets",
            )
            if any(key in value for key in extra):
                raise ValueError("legacy requests cannot select metadata payload classes")
            for key in extra:
                del request[key]
        elif request["version"] == 4:
            if not any(
                request[key]
                for key in (
                    "include_labels",
                    "include_attachments",
                    "include_releases",
                    "include_release_assets",
                )
            ):
                raise ValueError("version four requires a selected metadata payload class")
            if request["include_attachments"] and not request["include_metadata"]:
                raise ValueError("attachments require their selected issue/comment parents")
            if request["include_release_assets"] and not request["include_releases"]:
                raise ValueError("release assets require selected releases")
        if request["version"] == 1:
            if "inventory_id" in value or "inventory_digest" in value:
                raise ValueError("legacy requests cannot bind inventory")
            del request["inventory_id"], request["inventory_digest"]
        elif request["version"] < 5:
            _identifier(request["inventory_id"])
            if request["inventory_digest"] is None:
                raise ValueError("inventory digest is required")
        _identifier(request["source_instance_key"])
        _identifier(request["recipient_instance_key"])
        for item in request["repositories"]:
            _repository_segments(item["repository"])
    except (ValueError, TypeError, ValidationError, ProvisioningTargetConflict):
        raise SourceExportConflict("invalid source export selection") from None
    if request["source_instance_key"] == request["recipient_instance_key"]:
        raise SourceExportConflict("source and recipient must be different instances")
    if len({item["repository"] for item in request["repositories"]}) != len(
        request["repositories"]
    ) or len({item["global_id"] for item in request["repositories"]}) != len(
        request["repositories"]
    ):
        raise SourceExportConflict("source repositories must have unique native identities")
    request["repositories"].sort(key=lambda item: item["repository"])
    return request


class SourceExports:
    def __init__(
        self,
        state: StateStore,
        paths: RuntimePaths,
        references: LocalReferences | None = None,
        *,
        require_transport_trust: bool = False,
        capacity_check: CapacityCheck | None = None,
        check_cancellation: Callable[[str], None] | None = None,
    ):
        self.state, self.paths = state, paths
        self.require_transport_trust = require_transport_trust
        self.capacity_check = capacity_check
        self.check_cancellation = check_cancellation
        self.references = references or LocalReferences()
        self.profiles = ProfileService(state)
        try:
            self.max_git_bytes = int(os.environ.get("GITFERRY_EXPORT_MAX_GIT_BYTES", str(1024**3)))
        except ValueError:
            raise SourceExportConflict("export Git size limit must be a positive integer") from None
        if self.max_git_bytes <= 0:
            raise SourceExportConflict("export Git size limit must be a positive integer")

    def _check_capture_capacity(self, work: Path, inventory: InventoryDocument | None) -> None:
        if self.capacity_check is None:
            return
        expected = 64 * 1024**2
        if inventory is not None:
            for repository in inventory.repositories:
                expected += 3 * (repository.git_size_estimate_bytes or 0)
                expected += 2 * sum(
                    item.size_bytes or 0
                    for observation in repository.classes
                    if observation.content_class in repository.requested_classes
                    for item in observation.objects
                )
        demands = [CapacityDemand("work", "source-capture", work, expected)]
        roots = {"work": self.paths.work_directory}
        if self.paths.data_mount is not None:
            state = self.paths.state_database.parent
            demands.append(CapacityDemand("state", "capture-journal", state, 64 * 1024**2))
            roots["state"] = state
        report = self.capacity_check(demands, roots)
        if not report.fits:
            raise CapacityShortfallError(report)

    def _check_cancellation(self, export_id: str) -> None:
        if self.check_cancellation is not None:
            self.check_cancellation(export_id)

    def get(self, export_id: str) -> dict[str, Any]:
        _identifier(export_id)
        with self.state.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM source_exports WHERE export_id=?", (export_id,)
            ).fetchone()
        if row is None:
            raise KeyError("source export is unknown")
        return {
            "export_id": row["export_id"],
            "request": json.loads(row["request_json"]),
            "status": row["status"],
            "package_ref": row["export_id"],
            "package_digest": row["package_digest"],
            "error_code": row["error_code"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list(self) -> list[dict[str, Any]]:
        with self.state.read_connection() as connection:
            ids = [
                row[0]
                for row in connection.execute(
                    "SELECT export_id FROM source_exports ORDER BY created_at DESC LIMIT 100"
                )
            ]
        return [self.get(identifier) for identifier in ids]

    def prepare(self, value: Mapping[str, Any], *, export_id: str | None = None) -> dict[str, Any]:
        request = parse_export_request(value)
        identifier = export_id or "export-" + uuid.uuid4().hex
        _identifier(identifier)
        request_json = canonical_json(request)
        digest = hashlib.sha256(request_json.encode()).hexdigest()
        with self.state.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM source_exports WHERE export_id=?", (identifier,)
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != digest:
                    raise SourceExportConflict("export ID cannot be reused for a changed selection")
            else:
                self._inventory(request)
                profile = self.profiles._get(connection, request["source_instance_key"])
                self.profiles._check_revision(profile, request["source_profile_revision"])
                evidence = connection.execute(
                    "SELECT approved_identity FROM connection_checks "
                    "WHERE instance_key=? AND profile_revision=?",
                    (profile.instance_key, profile.revision),
                ).fetchone()
                recipient = connection.execute(
                    "SELECT 1 FROM instances WHERE instance_key=?",
                    (request["recipient_instance_key"],),
                ).fetchone()
                if (
                    not profile.locally_approved
                    or evidence is None
                    or not evidence[0]
                    or recipient is None
                ):
                    raise SourceExportConflict(
                        "source approval and local recipient registration are required"
                    )
                timestamp = now()
                connection.execute(
                    "INSERT INTO source_exports VALUES (?,?,?,?,'prepared',NULL,NULL,NULL,?,?)",
                    (identifier, digest, request_json, evidence[0], timestamp, timestamp),
                )
        return self.get(identifier)

    def _inventory(
        self, request: dict[str, Any], *, reobserve: bool = False
    ) -> InventoryDocument | None:
        if request["version"] in (1, 5, 6):
            return None  # Existing bounded exports remain explicit legacy selections.
        try:
            service = InventoryJobs(self.state, self.references, paths=self.paths)
            job = service.get(request["inventory_id"])
            expected = {
                key: request[key]
                for key in ("source_instance_key", "source_profile_revision", "repositories")
            }
            expected["requested_classes"] = export_classes(
                metadata=request["include_metadata"],
                members=request["include_members"],
                lfs=request.get("include_lfs", False),
                wiki=request.get("include_wiki", False),
                labels=request.get("include_labels", False),
                attachments=request.get("include_attachments", False),
                releases=request.get("include_releases", False),
                release_assets=request.get("include_release_assets", False),
            )
            if job["request"] != expected:
                raise InventoryError("inventory and export selections differ")
            return service.require_ready(
                request["inventory_id"], request["inventory_digest"], reobserve=reobserve
            )
        except (InventoryError, KeyError, ProfileConflict):
            raise SourceExportConflict(
                "reviewed inventory is unavailable, stale, blocked or belongs to another selection"
            ) from None

    def _check_local(self, export_id: str) -> dict[str, Any]:
        job = self.get(export_id)
        request = job["request"]
        profile = self.profiles.get(request["source_instance_key"])
        self.profiles._check_revision(profile, request["source_profile_revision"])
        with self.state.read_connection() as connection:
            row = connection.execute(
                "SELECT source_identity_json FROM source_exports WHERE export_id=?", (export_id,)
            ).fetchone()
            evidence = connection.execute(
                "SELECT approved_identity FROM connection_checks "
                "WHERE instance_key=? AND profile_revision=?",
                (profile.instance_key, profile.revision),
            ).fetchone()
        if not profile.locally_approved or evidence is None or evidence[0] != row[0]:
            raise SourceExportConflict("source approval changed after the export was prepared")
        return cast(dict[str, Any], json.loads(row[0]))

    def _root(self, root: Path) -> None:
        if root.is_symlink() or not root.is_dir():
            raise SourceExportConflict("source capture needs existing owned runtime directories")

    def _remove_capture_work(self, work: Path) -> None:
        if work.is_symlink() or (work.exists() and not work.is_dir()):
            raise RuntimeStorageError("source work path is not a managed directory")
        if work.exists():
            validate_data_mount(self.paths, work)
            refuse_mounted_subtree(work)
            shutil.rmtree(work)

    def run(
        self, export_id: str, *, after_publish_hook: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        with OperationExecutor(self.state, "source-" + uuid.uuid4().hex):
            return self._run_owned(export_id, after_publish_hook=after_publish_hook)

    def _run_owned(
        self, export_id: str, *, after_publish_hook: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        """Run while the caller owns this state's OperationExecutor lock."""
        _identifier(export_id)
        validate_data_mount(self.paths)
        self._root(self.paths.package_directory)
        self._root(self.paths.work_directory)
        destination = self.paths.package_directory / export_id
        work = self.paths.work_directory / export_id
        if work.is_dir():
            validate_data_mount(self.paths, work)
        if destination.is_dir():
            validate_data_mount(self.paths, destination)
        job = self.get(export_id)
        if job["status"] == "captured":
            if work.is_symlink() or (work.exists() and not work.is_dir()):
                raise SourceExportConflict("source work path is not an owned directory")
            if inspect_package(destination).digest_sha256 != job["package_digest"]:
                raise SourceExportConflict("confirmed source package bytes changed")
            self._remove_capture_work(work)
            return job
        try:
            if work.is_symlink() or (work.exists() and not work.is_dir()):
                raise SourceExportConflict("source work path is not an owned directory")
            self._check_local(export_id)
            if destination.exists() or destination.is_symlink():
                # A crash after publication needs no remote retry. Admit only
                # bytes matching the saved candidate and original local intent.
                record_source_capture(self.state, inspect_package(destination), export_id)
                return self.get(export_id)
            self._remove_capture_work(work)
            work.mkdir(mode=0o700)
            with self.state.transaction() as connection:
                connection.execute(
                    "UPDATE source_exports SET status='capturing', candidate_digest=NULL, "
                    "error_code=NULL, updated_at=? WHERE export_id=?",
                    (now(), export_id),
                )
            self._check_cancellation(export_id)
            artifact = self._capture(job, work)
            self._check_cancellation(export_id)
            self._check_local(export_id)
            validate_data_mount(self.paths, artifact.directory)
            with self.state.transaction() as connection:
                connection.execute(
                    "UPDATE source_exports SET candidate_digest=?, updated_at=? WHERE export_id=?",
                    (artifact.digest_sha256, now(), export_id),
                )
            for member in artifact.files:
                with (artifact.directory / member).open("rb") as stream:
                    os.fsync(stream.fileno())
            for path in sorted(
                (p for p in artifact.directory.rglob("*") if p.is_dir()),
                key=lambda p: len(p.parts),
                reverse=True,
            ):
                _sync_directory(path)
            _sync_directory(artifact.directory)
            self._check_cancellation(export_id)
            _rename_noreplace(artifact.directory, destination)
            _sync_directory(destination.parent)
            if after_publish_hook is not None:
                after_publish_hook()
            record_source_capture(self.state, inspect_package(destination), export_id)
        except SourceExportCancelled:
            with self.state.transaction() as connection:
                connection.execute(
                    "UPDATE source_exports SET status='prepared',candidate_digest=NULL,"
                    "error_code=NULL,updated_at=? WHERE export_id=? AND status='capturing'",
                    (now(), export_id),
                )
            raise
        except Exception as error:
            code = "source-capture-not-confirmed"
            if isinstance(error, CapacityShortfallError):
                code = "export-storage-insufficient"
            elif isinstance(error, GitStorageUnavailable):
                code = "export-git-storage-failed"
            elif isinstance(error, (CapacityPreflightError, RuntimeStorageError)):
                code = "export-storage-unavailable"
            with self.state.transaction() as connection:
                connection.execute(
                    "UPDATE source_exports SET status='failed', "
                    "error_code=?, updated_at=? "
                    "WHERE export_id=? AND status!='captured'",
                    (code, now(), export_id),
                )
            raise
        finally:
            if not work.is_symlink() and work.is_dir():
                self._remove_capture_work(work)
        return self.get(export_id)

    def _capture(self, job: dict[str, Any], work: Path) -> PackageArtifact:
        request = job["request"]
        inventory = self._inventory(request)
        self._check_capture_capacity(work, inventory)
        export_id = job["export_id"]
        if inventory is not None:
            self._inventory(request, reobserve=True)
            self._check_cancellation(export_id)
        source = request["source_instance_key"]
        profile = self.profiles.get(source)
        self.profiles._check_revision(profile, request["source_profile_revision"])
        if not profile.locally_approved:
            raise SourceExportConflict("source approval is required before reading")
        references = _SourceReferences(self.references, profile.credential_ref, profile.ca_ref)
        evidence = probe_connection(
            self.profiles, source, expected_revision=profile.revision, references=references
        )
        if evidence["requires_approval"] or evidence["observed_identity"] != self._check_local(
            job["export_id"]
        ):
            raise SourceExportConflict("source connection evidence changed")
        token = references.token(profile.credential_ref)
        context, _ = references.tls(profile.ca_ref)
        if request["version"] in (5, 6):
            return self._capture_return(
                job, work, profile.base_url, evidence["login"], token, context
            )
        selections = request["repositories"]
        options = {
            "include_metadata": request["include_metadata"],
            "include_members": request["include_members"],
            "include_labels": request.get("include_labels", False),
            "include_attachments": request.get("include_attachments", False),
            "include_releases": request.get("include_releases", False),
            "include_release_assets": request.get("include_release_assets", False),
        }
        snapshot = capture_source(profile.base_url, token, context, selections, **options)
        package, metadata = build_source_documents(
            self.state,
            snapshot,
            export_id=job["export_id"],
            created_at=job["created_at"],
            source=source,
            recipient=request["recipient_instance_key"],
            include_metadata=request["include_metadata"],
            include_labels=request.get("include_labels", False),
            include_attachments=request.get("include_attachments", False),
            include_releases=request.get("include_releases", False),
            include_release_assets=request.get("include_release_assets", False),
        )
        directory = work / "package"
        directory.mkdir(mode=0o700)
        # Git uses the same captured trust anchors as the API, not a reopened CA reference.
        anchors = context.get_ca_certs(binary_form=True)
        if not anchors:
            raise ConnectionUnavailable("source Git capture needs a usable CA trust snapshot")
        ca = work / "captured-ca.pem"
        ca.write_text(
            "".join(ssl.DER_cert_to_PEM_cert(certificate) for certificate in anchors),
            encoding="ascii",
        )
        with GiteaBundlePusher(
            directory, work, profile.base_url, evidence["login"], token, ca_file=ca
        ) as git:
            remaining_bytes = self.max_git_bytes
            for index, selected in enumerate(package["repositories"]):
                self._check_cancellation(export_id)
                native = selections[index]
                bundle = git.export_bundle(
                    selected["repository"],
                    member=f"bundles/{index}.bundle",
                    expected_repository_id=native["global_id"],
                    max_bytes=remaining_bytes,
                )
                if bundle is not None:
                    remaining_bytes -= bundle.size
                    selected["bundle"] = {
                        "path": bundle.member,
                        "size": bundle.size,
                        "sha256": bundle.sha256,
                    }
            if request["version"] >= 3:
                if inventory is None or inventory.schema_version < 2:
                    raise SourceExportConflict(
                        "native payload capture requires a native-capable inventory version"
                    )
                from gitferry.gitea_lfs import GiteaLFSClient
                from gitferry.lfs_payloads import LFSPointer

                for selected in package["repositories"]:
                    self._check_cancellation(export_id)
                    reviewed = next(
                        r for r in inventory.repositories if r.repository == selected["repository"]
                    )
                    classes = {c.content_class: c for c in reviewed.classes}
                    selected["lfs"] = None
                    selected["wiki"] = None
                    if request["include_lfs"]:
                        selected["lfs"] = []
                        with GiteaLFSClient(
                            profile.base_url,
                            selected["repository"],
                            evidence["login"],
                            token,
                            verify=context,
                        ) as lfs:
                            for item in classes["lfs"].objects:
                                self._check_cancellation(export_id)
                                if item.size_bytes is None:
                                    raise SourceExportConflict("LFS inventory has no verified size")
                                pointer = LFSPointer(item.key, item.size_bytes)
                                member = "lfs/" + pointer.oid
                                # Content-addressed objects can be shared by selected repositories.
                                if not (directory / member).exists():
                                    lfs.fetch(pointer, directory, member, max_bytes=remaining_bytes)
                                    remaining_bytes -= pointer.size
                                else:
                                    lfs.inspect(pointer)
                                selected["lfs"].append(
                                    {
                                        "oid": pointer.oid,
                                        "size": pointer.size,
                                        "sha256": pointer.oid,
                                        "path": member,
                                    }
                                )
                    if request["include_wiki"]:
                        facts = classes["wiki"].objects[0].facts
                        wiki_bundle = git.export_bundle(
                            selected["repository"],
                            member=f"wikis/{reviewed.native_id}.bundle",
                            expected_repository_id=reviewed.native_id,
                            max_bytes=remaining_bytes,
                            wiki=True,
                        )
                        selected["wiki"] = {
                            "state": facts["state"],
                            "refs": facts["refs"],
                            "bundle": None,
                        }
                        if wiki_bundle is not None:
                            remaining_bytes -= wiki_bundle.size
                            selected["wiki"]["bundle"] = {
                                "path": wiki_bundle.member,
                                "size": wiki_bundle.size,
                                "sha256": wiki_bundle.sha256,
                            }
                        if (
                            git._git_remote(
                                "ls-remote", git._wiki_url(selected["repository"]), None
                            )
                            != facts["refs"]
                        ):
                            raise SourceExportConflict("wiki refs differ from reviewed inventory")
            if request["version"] == 4:
                from gitferry.gitea_metadata import GiteaMetadataClient

                asset_sources = native_assets(snapshot)
                (directory / "assets").mkdir(mode=0o700, exist_ok=True)
                content_client = GiteaMetadataClient(
                    profile.base_url,
                    username=evidence["login"],
                    token=token,
                    verify=context,
                )
                with content_client:
                    for item in package["content"]:
                        self._check_cancellation(export_id)
                        if item["kind"] not in ("attachment", "release_asset"):
                            continue
                        key = (item["repository"], item["kind"], item["source_native_id"])
                        remaining_bytes -= download_asset_member(
                            content_client, asset_sources[key], directory, item, remaining_bytes
                        )
            observed = capture_source(profile.base_url, token, context, selections, **options)
            if canonical_json(observed) != canonical_json(snapshot):
                raise SourceExportConflict("selected source data changed while capturing")
            # Check all refs once more after the full selected-data reread.
            from gitferry.provisioning import BundleIntent

            for selected in package["repositories"]:
                self._check_cancellation(export_id)
                payload = selected["bundle"]
                if payload:
                    observed_refs = git.check_remote(
                        selected["repository"],
                        bundle=BundleIntent(payload["path"], payload["sha256"], payload["size"]),
                        expected_empty=False,
                    )
                    if inventory is not None:
                        from gitferry.package_inventory import expected_git_refs

                        if observed_refs != expected_git_refs(inventory, selected["repository"]):
                            raise SourceExportConflict("Git bundle differs from reviewed inventory")
                elif git._git_remote(
                    "ls-remote", git._repository_url(selected["repository"]), None
                ):
                    raise SourceExportConflict(
                        "empty source repository acquired refs during capture"
                    )
        if inventory is not None:
            from gitferry.package_inventory import attach_inventory

            self._check_cancellation(export_id)
            self._inventory(request, reobserve=True)
            self._check_cancellation(export_id)
            attach_inventory(
                directory,
                package,
                inventory,
                snapshot,
                include_members=request["include_members"],
                include_lfs=request.get("include_lfs", False),
                include_wiki=request.get("include_wiki", False),
                include_labels=request.get("include_labels", False),
                include_attachments=request.get("include_attachments", False),
                include_releases=request.get("include_releases", False),
                include_release_assets=request.get("include_release_assets", False),
            )
        if metadata is not None:
            manifest = write_transport(directory / "metadata", metadata)
            package["metadata"]["digest_sha256"] = manifest.digest_sha256
        return write_package(directory, package)

    def _capture_return(
        self,
        job: dict[str, Any],
        work: Path,
        base_url: str,
        login: str,
        token: str,
        context: ssl.SSLContext,
    ) -> PackageArtifact:
        """Build return facts from admitted forward bytes, local evidence and a live B capture."""

        from gitferry.package_admission import PackageAdmissions
        from gitferry.package_inventory import expected_git_refs, read_inventory

        request = job["request"]
        forward_id = request["forward_package_id"]
        forward_digest = request["forward_package_digest"]
        try:
            with self.state.read_connection() as connection:
                receipt = connection.execute(
                    "SELECT package_ref FROM package_receipts WHERE package_id=? "
                    "AND digest_sha256=? AND target_instance_key=?",
                    (forward_id, forward_digest, request["source_instance_key"]),
                ).fetchone()
            if receipt is None:
                raise ValueError("forward receipt is unavailable")
            forward = PackageAdmissions(
                self.state, self.paths, require_trust=self.require_transport_trust
            ).verify_receipt(
                str(receipt["package_ref"]),
                target_instance_key=request["source_instance_key"],
                expected_digest=forward_digest,
            )
            inventory = read_inventory(forward.directory, forward.document)
            if inventory is None:
                raise ValueError("forward package has no reviewed inventory")
        except (KeyError, PackageError, ValueError):
            raise SourceExportConflict(
                "return export requires the admitted forward package and its reviewed inventory"
            ) from None
        if (
            forward.document["sender"]["instance_key"] != request["recipient_instance_key"]
            or forward.document["recipient"]["instance_key"] != request["source_instance_key"]
        ):
            raise SourceExportConflict("return export direction differs from the forward package")
        # A Git-only return stays byte-compatible with the v5 contract.
        joint = request.get("version") == 6
        forward_metadata = load_package_metadata(forward) if joint else None

        forward_by_scope = {
            selected["repository"]: selected for selected in forward.document["repositories"]
        }
        directory = work / "package"
        directory.mkdir(mode=0o700)
        anchors = context.get_ca_certs(binary_form=True)
        if not anchors:
            raise ConnectionUnavailable("return Git capture needs a usable CA trust snapshot")
        ca = work / "captured-return-ca.pem"
        ca.write_text(
            "".join(ssl.DER_cert_to_PEM_cert(certificate) for certificate in anchors),
            encoding="ascii",
        )
        repositories: list[dict[str, Any]] = []
        with GiteaBundlePusher(directory, work, base_url, login, token, ca_file=ca) as git:
            remaining_bytes = self.max_git_bytes
            for index, selected in enumerate(request["repositories"]):
                self._check_cancellation(job["export_id"])
                scope = selected["repository"]
                original = forward_by_scope.get(scope)
                if original is None:
                    raise SourceExportConflict(
                        "return selection includes a repository absent from the forward package"
                    )
                source_origin = original["origin"]
                repository_origin_id = origin_id(
                    source_origin["instance_key"],
                    scope,
                    "repository",
                    source_origin["global_id"],
                )
                try:
                    mapping = self.state.get_object_mapping(
                        repository_origin_id, request["source_instance_key"]
                    )
                    observation = self.state.get_git_import_observation(
                        forward_package_id=forward_id,
                        origin_id=repository_origin_id,
                        target_instance_key=request["source_instance_key"],
                    )
                except KeyError:
                    raise SourceExportConflict(
                        "return selection has no confirmed local Git import observation"
                    ) from None
                if (
                    mapping.target_repository_scope != scope
                    or mapping.target_global_id != selected["global_id"]
                    or observation.forward_package_digest != forward_digest
                    or observation.target_repository_scope != scope
                    or (observation.ruleset_name, observation.ruleset_version)
                    != ("git-ref-return", 1)
                ):
                    raise SourceExportConflict(
                        "return selection conflicts with its local repository mapping"
                    )
                bundle = git.export_bundle(
                    scope,
                    member=f"bundles/{index}.bundle",
                    expected_repository_id=mapping.target_global_id,
                    max_bytes=remaining_bytes,
                )
                desired = (
                    {}
                    if bundle is None
                    else git.check_remote(
                        scope,
                        bundle=BundleIntent(bundle.member, bundle.sha256, bundle.size),
                        expected_empty=False,
                    )
                )
                payload = None
                if bundle is not None:
                    remaining_bytes -= bundle.size
                    payload = {
                        "path": bundle.member,
                        "size": bundle.size,
                        "sha256": bundle.sha256,
                    }
                repositories.append(
                    {
                        "origin": {
                            "instance_key": source_origin["instance_key"],
                            "global_id": source_origin["global_id"],
                        },
                        "repository": scope,
                        "bundle": payload,
                        "comparison": {
                            "original_baseline": expected_git_refs(inventory, scope),
                            "confirmed_import": observation.observed,
                            "desired": desired,
                        },
                    }
                )
        package = build_return_package(
            self.state,
            package_id=job["export_id"],
            transfer_round_id=job["export_id"],
            created_at=job["created_at"],
            sender=request["source_instance_key"],
            recipient=request["recipient_instance_key"],
            forward_package_id=forward_id,
            forward_package_digest=forward_digest,
            repositories=repositories,
            limitations=[
                "Git return carries selected ordinary refs only; LFS and wiki return are not yet "
                "supported."
            ],
        )
        if forward_metadata is not None:
            include_labels = forward_selects_labels(forward)
            include_releases = forward_selects_releases(forward)
            asset_kinds = selected_asset_kinds(forward)
            options: dict[str, Any] = {
                "include_metadata": True,
                "include_members": False,
                "include_labels": include_labels,
                "include_releases": include_releases,
                "include_attachments": "attachment" in asset_kinds,
                "include_release_assets": "release_asset" in asset_kinds,
            }
            snapshot = capture_source(
                base_url,
                token,
                context,
                request["repositories"],
                **options,
            )
            carrier, captured = build_source_documents(
                self.state,
                snapshot,
                export_id=job["export_id"],
                created_at=job["created_at"],
                source=request["source_instance_key"],
                recipient=request["recipient_instance_key"],
                include_metadata=True,
                include_labels=include_labels,
                include_releases=include_releases,
                include_attachments=options["include_attachments"],
                include_release_assets=options["include_release_assets"],
            )
            if captured is None:
                raise SourceExportConflict("selected metadata capture is unavailable")
            try:
                returned_assignments = build_assignment_returns(
                    self.state, forward, forward_metadata, carrier, captured
                )
                returned = build_metadata_return(
                    self.state,
                    forward_metadata,
                    captured,
                    include_parent_facts=True,
                    include_origins=frozenset(
                        issue_origin_id(row["issue_origin"]) for row in returned_assignments
                    ),
                )
                returned_labels = build_label_return(self.state, forward, carrier)
                returned_releases = build_release_returns(self.state, forward, carrier)
                returned_assets = []
                if asset_kinds:
                    from gitferry.gitea_metadata import GiteaMetadataClient

                    content_client = GiteaMetadataClient(
                        base_url, username=login, token=token, verify=context
                    )
                    with content_client:
                        returned_assets = build_asset_returns(
                            self.state,
                            forward,
                            carrier,
                            snapshot,
                            content_client,
                            directory,
                            remaining_bytes,
                        )
                    observed = capture_source(
                        base_url, token, context, request["repositories"], **options
                    )
                    if canonical_json(observed) != canonical_json(snapshot):
                        raise SourceExportConflict(
                            "selected data changed while capturing return assets"
                        )
            except (KeyError, ManifestConflict, PackageError, ValueError) as exc:
                raise SourceExportConflict(
                    "return metadata conflicts with the forward copy"
                ) from exc
            included_issues = {
                (
                    item["origin"]["instance_key"],
                    item["origin"]["repository"],
                    item["origin"]["global_id"],
                )
                for item in returned["objects"]
                if item["origin"]["object_type"] == "issue"
            }
            descriptor = carrier["metadata"]
            descriptor["issue_authors"] = [
                entry
                for entry in descriptor["issue_authors"]
                if (
                    entry["origin"]["instance_key"],
                    entry["origin"]["repository"],
                    entry["origin"]["global_id"],
                )
                in included_issues
            ]
            selected_authors = [item["author"] for item in descriptor["issue_authors"]] + [
                item["author"]
                for item in returned["objects"]
                if item["origin"]["object_type"] == "issue_comment"
            ]
            selected_authors.extend(item["author"] for item in returned_releases)
            author_keys = {
                (author["realm_key"], author["login"], author["external_id"], author["ou_path"])
                for author in selected_authors
            }
            returned["identity_claims"] = [
                claim
                for claim in returned["identity_claims"]
                if (claim["realm_key"], claim["login"], claim["external_id"], claim["ou_path"])
                in author_keys
            ]
            metadata = write_transport(directory / "metadata", returned)
            descriptor["digest_sha256"] = metadata.digest_sha256
            realm_keys = {key[0] for key in author_keys}
            package.update(
                schema_version=6,
                metadata=descriptor,
                realms=[realm for realm in carrier["realms"] if realm["realm_key"] in realm_keys],
            )
            if returned_labels:
                package["return_labels"] = returned_labels
            if returned_assignments:
                package["return_label_assignments"] = returned_assignments
            if returned_releases:
                package["return_releases"] = returned_releases
            if returned_assets:
                package["return_assets"] = returned_assets
            package["limitations"].append(
                "Joint return covers issues, normal comments, selected labels, releases and new "
                "assets. Original creation times remain separate from native target times. "
                "Existing binary replacements are unsupported."
            )
        return write_package(directory, package)


__all__ = [
    "SourceExportConflict",
    "SourceExports",
    "parse_export_request",
    "SourceSnapshotError",
    "GiteaBundleError",
    "PackageError",
    "ProfileConflict",
]
