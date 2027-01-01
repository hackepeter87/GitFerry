"""Local intake of validated package facts; imported files never grant authority."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import nullcontext
from typing import Any

from gitferry.application_package import (
    PackageArtifact,
    PackageError,
    inspect_package,
    load_package_metadata,
)
from gitferry.connection_profiles import _identifier
from gitferry.package_inventory import inventory_report
from gitferry.package_trust import verify_package_trust
from gitferry.runtime import RuntimePaths
from gitferry.state_codec import canonical_json, now
from gitferry.state_store import StateStore
from gitferry.transfer_plans import PlanConflict, PlanService
from gitferry.transport import TransportArtifact
from gitferry.transport_state import (
    _check_endpoint,
    _insert_origin,
    _insert_replica,
    _instance,
    _portable_origin,
    _record_in_connection,
)
from gitferry.transport_trust import transport_writer_lock


class PackageAdmissionConflict(PackageError):
    """Received facts disagree with immutable bytes or local authority."""


class PackagePlanReviewStale(PackageAdmissionConflict):
    """The package plan review no longer matches the current local selection."""


class ReturnBaselineMismatch(PackageAdmissionConflict):
    """The return comparison differs from the original local export."""


class PackageRecipientMismatch(PackageAdmissionConflict):
    """The package names a different recipient from the selected local target."""


def _forward_baselines(
    paths: RuntimePaths,
    state: StateStore,
    artifact: PackageArtifact,
    *,
    forward_package: PackageArtifact | None = None,
) -> dict[str, dict[str, str]] | None:
    """Load Git baselines only from the locally admitted forward package."""
    if (
        artifact.document.get("schema_version") not in (5, 6)
        or artifact.document.get("mode") != "return"
    ):
        return None
    forward = forward_package or _local_forward_package(paths, state, artifact)
    if forward is None:
        return None
    from gitferry.package_inventory import expected_git_refs, read_inventory

    try:
        inventory = read_inventory(forward.directory, forward.document)
    except (OSError, PackageError):
        return None
    if inventory is None:
        return None
    return {
        selected["repository"]: expected_git_refs(inventory, selected["repository"])
        for selected in forward.document["repositories"]
    }


def _local_forward_package(
    paths: RuntimePaths, state: StateStore, artifact: PackageArtifact
) -> PackageArtifact | None:
    """Resolve the exact outer forward package from local receipt/export state."""
    reference = artifact.document["forward_reference"]
    with state.read_connection() as connection:
        receipt = connection.execute(
            "SELECT package_ref,target_instance_key,digest_sha256 FROM package_receipts "
            "WHERE package_id=? AND digest_sha256=?",
            (reference["package_id"], reference["digest_sha256"]),
        ).fetchone()
        exported = connection.execute(
            "SELECT export_id,request_json,package_digest FROM source_exports "
            "WHERE export_id=? AND package_digest=? AND status='captured'",
            (reference["package_id"], reference["digest_sha256"]),
        ).fetchone()
    package_ref: str
    if receipt is not None:
        if receipt["target_instance_key"] != artifact.document["sender"]["instance_key"]:
            return None
        package_ref = str(receipt["package_ref"])
    elif exported is not None:
        request = json.loads(exported["request_json"])
        if request.get("recipient_instance_key") != artifact.document["sender"]["instance_key"]:
            return None
        package_ref = str(exported["export_id"])
    else:
        return None
    try:
        forward = inspect_package(paths.package_directory / package_ref)
    except (OSError, PackageError):
        return None
    if (
        forward.document.get("package_id") != reference["package_id"]
        or forward.digest_sha256 != reference["digest_sha256"]
    ):
        return None
    return forward


def _authority(connection: sqlite3.Connection, target: str, revision: int) -> str:
    row = connection.execute(
        "SELECT approved_identity FROM connection_checks WHERE instance_key=?", (target,)
    ).fetchone()
    if row is None or not row[0]:
        raise PackageAdmissionConflict("target connection needs local approval")
    digest = hashlib.sha256(row[0].encode()).hexdigest()
    try:
        PlanService._profile(connection, target, revision, digest)
    except PlanConflict as exc:
        raise PackagePlanReviewStale(
            "target authority changed; refresh the package review"
        ) from exc
    return digest


def _local_replicas(
    connection: sqlite3.Connection, artifact: TransportArtifact, target: str
) -> None:
    # Portable observations may describe remote copies. A claim about this local
    # target cannot establish a new trusted target mapping without reconciliation.
    for item in artifact.document["objects"]:
        _instance(connection, item["origin"]["instance_key"])
        identifier, _ = _portable_origin(item)
        if (
            item["origin"]["instance_key"] == target
            and connection.execute(
                "SELECT 1 FROM object_origins WHERE origin_id=?", (identifier,)
            ).fetchone()
            is None
        ):
            raise PackageAdmissionConflict("package proposes an unverified local object origin")
        for replica in item["replicas"]:
            if (
                replica["instance_key"] == target
                and connection.execute(
                    "SELECT 1 FROM object_mappings WHERE origin_id=? AND target_instance_key=?",
                    (identifier, target),
                ).fetchone()
                is None
            ):
                raise PackageAdmissionConflict(
                    "package proposes an unverified local target replica"
                )


def _facts(
    connection: sqlite3.Connection,
    artifact: PackageArtifact,
    package_ref: str,
    target: str,
    *,
    return_baselines: dict[str, dict[str, str]] | None = None,
    forward_package: PackageArtifact | None = None,
) -> dict[str, Any]:
    document = artifact.document
    if document.get("schema_version") in (5, 6) and document.get("mode") == "return":
        if return_baselines is None:
            raise PackageAdmissionConflict("return package has no immutable local forward baseline")
        for selected in document["repositories"]:
            expected = return_baselines.get(str(selected["repository"]))
            if expected is None or expected != selected["comparison"]["original_baseline"]:
                raise ReturnBaselineMismatch(
                    "return package baseline differs from immutable local forward baseline"
                )
        facts = _return_facts(connection, artifact, package_ref, target)
        if document["schema_version"] == 6:
            metadata = load_package_metadata(artifact)
            forward = forward_package
            if forward is None or forward.document.get("metadata") is None:
                raise PackageAdmissionConflict(
                    "metadata return has no exact locally captured forward package"
                )
            forward_metadata = load_package_metadata(forward)
            reference = metadata.document.get("forward_reference")
            expected_reference = {
                "manifest_id": forward_metadata.document["manifest_id"],
                "digest_sha256": forward_metadata.digest_sha256,
            }
            if reference != expected_reference:
                raise PackageAdmissionConflict(
                    "metadata return does not reference the metadata in the local forward package"
                )
            descriptor = document["metadata"]
            if (
                descriptor["manifest_id"] != metadata.document["manifest_id"]
                or descriptor["digest_sha256"] != metadata.digest_sha256
                or metadata.document.get("mode") != "return"
            ):
                raise PackageAdmissionConflict(
                    "metadata return descriptor differs from its verified manifest"
                )
            # Validate target claims before recording. The savepoint used by review rolls
            # these facts back; selection therefore also understands origins from bytes.
            _local_replicas(connection, metadata, target)
            admitted = _record_in_connection(
                connection, metadata, local_instance_key=target, direction="received"
            )
            from gitferry.asset_return import admit_asset_returns
            from gitferry.label_assignment_return import admit_assignment_returns
            from gitferry.label_return import admit_return_labels
            from gitferry.release_return import admit_release_returns

            labels = admit_return_labels(connection, artifact, forward)
            releases = admit_release_returns(connection, artifact, forward)
            assets = admit_asset_returns(connection, artifact, forward)
            admit_assignment_returns(connection, artifact, forward)
            facts["origin_ids"] = sorted(
                set(facts["origin_ids"])
                | set(admitted.origin_ids)
                | set(labels)
                | set(releases)
                | set(assets)
            )
            blocked_statuses = {}
            for operation_id in admitted.blocked_operations:
                row = connection.execute(
                    "SELECT status FROM operations WHERE operation_id=?", (operation_id,)
                ).fetchone()
                if row is not None:
                    blocked_statuses[operation_id] = str(row["status"])
            facts["blocked_operations"] = [
                {"operation_id": operation_id, "status": blocked_statuses.get(operation_id)}
                for operation_id in admitted.blocked_operations
            ]
            facts["metadata_manifest_id"] = admitted.manifest_id
            facts["metadata_digest_sha256"] = admitted.digest_sha256
        return facts
    if document["recipient"]["instance_key"] != target:
        raise PackageAdmissionConflict("package recipient is not the locally selected target")
    _check_endpoint(connection, document["sender"], role="sender")
    _check_endpoint(connection, document["recipient"], role="recipient")
    previous = connection.execute(
        "SELECT * FROM package_receipts WHERE package_id=?", (document["package_id"],)
    ).fetchone()
    if previous is not None and (
        previous["digest_sha256"] != artifact.digest_sha256
        or previous["target_instance_key"] != target
    ):
        raise PackageAdmissionConflict("package ID already identifies different received bytes")
    reference = connection.execute(
        "SELECT package_id FROM package_receipts WHERE package_ref=?", (package_ref,)
    ).fetchone()
    if reference is not None and reference[0] != document["package_id"]:
        raise PackageAdmissionConflict("local package reference already belongs to another package")

    origins: set[str] = set()
    for repository in document["repositories"]:
        organization = repository["organization"]
        structures = [
            ("organization", organization["name"], organization["origin"]),
            ("repository", repository["repository"], repository["origin"]),
        ]
        structures.extend(
            ("team", organization["name"], team["origin"]) for team in repository["teams"]
        )
        for kind, scope, identity in structures:
            _instance(connection, identity["instance_key"])
            portable = {**identity, "repository": scope, "object_type": kind}
            identifier, _ = _portable_origin({"origin": portable})
            prior_scopes = connection.execute(
                "SELECT origin_repository_scope FROM object_origins "
                "WHERE origin_instance_key=? AND object_type=? AND origin_global_id=?",
                (identity["instance_key"], kind, identity["global_id"]),
            ).fetchall()
            if any(row[0] != scope for row in prior_scopes):
                raise PackageAdmissionConflict(
                    "package structure scope disagrees with its known permanent origin"
                )
            if (
                identity["instance_key"] == target
                and connection.execute(
                    "SELECT 1 FROM object_origins WHERE origin_id=?", (identifier,)
                ).fetchone()
                is None
            ):
                raise PackageAdmissionConflict(
                    "package proposes an unverified local structure origin"
                )
            identifier = _insert_origin(connection, {"origin": portable})
            origins.add(identifier)
            # This is the origin-side copy, not a newly approved local target copy.
            if identity["instance_key"] != target:
                _insert_replica(
                    connection,
                    identifier,
                    kind,
                    {
                        "instance_key": identity["instance_key"],
                        "repository": scope,
                        "global_id": identity["global_id"],
                    },
                )
        if document["schema_version"] >= 2:
            # Source-copy observations are scoped to the sender, not reinterpreted origins.
            copies = [
                ("organization", organization["name"], organization),
                ("repository", repository["repository"], repository),
            ]
            copies.extend(("team", organization["name"], team) for team in repository["teams"])
            for kind, scope, copied in copies:
                identifier, _ = _portable_origin(
                    {"origin": {**copied["origin"], "repository": scope, "object_type": kind}}
                )
                _insert_replica(
                    connection,
                    identifier,
                    kind,
                    {
                        "instance_key": document["sender"]["instance_key"],
                        "repository": scope,
                        "global_id": copied["source_native_id"],
                    },
                )
    if document["metadata"] is not None:
        metadata = load_package_metadata(artifact)
        _local_replicas(connection, metadata, target)
        admitted = _record_in_connection(
            connection, metadata, local_instance_key=target, direction="received"
        )
        origins.update(admitted.origin_ids)
    for item in sorted(
        document.get("content", []),
        key=lambda value: value["kind"] in ("attachment", "release_asset"),
    ):
        identity = item["origin"]
        _instance(connection, identity["instance_key"])
        portable = dict(identity)
        if "parent_origin" in item:
            portable["parent_origin"] = item["parent_origin"]
        identifier, _ = _portable_origin({"origin": portable})
        if (
            identity["instance_key"] == target
            and connection.execute(
                "SELECT 1 FROM object_origins WHERE origin_id=?", (identifier,)
            ).fetchone()
            is None
        ):
            raise PackageAdmissionConflict("package proposes an unverified local metadata origin")
        identifier = _insert_origin(connection, {"origin": portable})
        origins.add(identifier)
        if identity["instance_key"] != target:
            _insert_replica(
                connection,
                identifier,
                item["kind"],
                {
                    "instance_key": document["sender"]["instance_key"],
                    "repository": item["repository"],
                    "global_id": item["source_native_id"],
                    "native_created_at": item.get("source_created_at"),
                },
            )
    blocked: list[dict[str, Any]] = []
    for identifier in sorted(origins):
        blocked.extend(
            dict(row)
            for row in connection.execute(
                "SELECT operation_id,status FROM operations WHERE origin_id=? "
                "AND target_instance_key=? "
                "AND status IN "
                "('outcome_unknown','executing','conflict','failed','blocked_parent')",
                (identifier, target),
            )
        )
    if previous is None:
        connection.execute(
            "INSERT INTO package_receipts VALUES (?,?,?,?,?,?)",
            (
                document["package_id"],
                artifact.digest_sha256,
                target,
                package_ref,
                canonical_json(document),
                now(),
            ),
        )
    return {
        "package_id": document["package_id"],
        "digest_sha256": artifact.digest_sha256,
        "target_instance_key": target,
        "origin_ids": sorted(origins),
        "blocked_operations": blocked,
        "replay": previous is not None,
        "inventory_complete": False,
        "content_inventory": inventory_report(artifact.directory, document),
        "limitations": document["limitations"],
        "realms": document["realms"],
        "execution_authorized": False,
    }


def _return_facts(
    connection: sqlite3.Connection, artifact: PackageArtifact, package_ref: str, target: str
) -> dict[str, Any]:
    """Admit only return facts that already have a locally trusted forward copy."""
    document = artifact.document
    if document["recipient"]["instance_key"] != target:
        raise PackageAdmissionConflict("package recipient is not the locally selected target")
    _check_endpoint(connection, document["sender"], role="sender")
    _check_endpoint(connection, document["recipient"], role="recipient")
    forward = document["forward_reference"]
    known = connection.execute(
        "SELECT package_id,digest_sha256,target_instance_key FROM package_receipts "
        "WHERE package_id = ?",
        (forward["package_id"],),
    ).fetchone()
    if known is None:
        exported = connection.execute(
            "SELECT export_id,package_digest,request_json FROM source_exports "
            "WHERE export_id = ? AND status = 'captured'",
            (forward["package_id"],),
        ).fetchone()
        if exported is None or exported["package_digest"] != forward["digest_sha256"]:
            raise PackageAdmissionConflict(
                "return references an unknown or mismatched forward package"
            )
        # A locally captured forward package was addressed to the environment
        # that is now sending the return package back.
        known_sender = json.loads(exported["request_json"])["recipient_instance_key"]
    else:
        if known["digest_sha256"] != forward["digest_sha256"]:
            raise PackageAdmissionConflict(
                "return references an unknown or mismatched forward package"
            )
        known_sender = known["target_instance_key"]
    if known_sender != document["sender"]["instance_key"]:
        raise PackageAdmissionConflict("return references an unknown or mismatched forward package")
    previous = connection.execute(
        "SELECT * FROM package_receipts WHERE package_id = ?", (document["package_id"],)
    ).fetchone()
    if previous is not None and (
        previous["digest_sha256"] != artifact.digest_sha256
        or previous["target_instance_key"] != target
    ):
        raise PackageAdmissionConflict("package ID already identifies different received bytes")
    package_ref_row = connection.execute(
        "SELECT package_id FROM package_receipts WHERE package_ref = ?", (package_ref,)
    ).fetchone()
    if package_ref_row is not None and package_ref_row[0] != document["package_id"]:
        raise PackageAdmissionConflict("local package reference already belongs to another package")

    origins: list[str] = []
    for repository in document["repositories"]:
        origin = repository["origin"]
        row = connection.execute(
            "SELECT origin_id FROM object_origins WHERE origin_instance_key = ? "
            "AND origin_repository_scope = ? AND object_type = 'repository' "
            "AND origin_global_id = ?",
            (origin["instance_key"], repository["repository"], origin["global_id"]),
        ).fetchone()
        if row is None:
            raise PackageAdmissionConflict("return repository origin is not locally known")
        mapping = connection.execute(
            "SELECT target_repository_scope,target_global_id FROM object_mappings "
            "WHERE origin_id = ? AND target_instance_key = ?",
            (row["origin_id"], target),
        ).fetchone()
        if mapping is None or mapping["target_repository_scope"] != repository["repository"]:
            raise PackageAdmissionConflict("return repository has no matching local replica")
        if str(origin["instance_key"]) == target and str(mapping["target_global_id"]) != str(
            origin["global_id"]
        ):
            raise PackageAdmissionConflict(
                "return repository replica identity conflicts with local mapping"
            )
        origins.append(str(row["origin_id"]))

    if previous is None:
        connection.execute(
            "INSERT INTO package_receipts VALUES (?,?,?,?,?,?)",
            (
                document["package_id"],
                artifact.digest_sha256,
                target,
                package_ref,
                canonical_json(document),
                now(),
            ),
        )
    return {
        "package_id": document["package_id"],
        "digest_sha256": artifact.digest_sha256,
        "target_instance_key": target,
        "origin_ids": sorted(origins),
        "blocked_operations": [],
        "replay": previous is not None,
        "inventory_complete": False,
        "content_inventory": {"status": "not-applicable", "classes": []},
        "limitations": document["limitations"],
        "realms": [],
        "execution_authorized": False,
        "forward_reference": forward,
    }


class PackageAdmissions:
    def __init__(self, state: StateStore, paths: RuntimePaths, *, require_trust: bool = False):
        self.state, self.paths = state, paths
        self.require_trust = require_trust

    @staticmethod
    def _ready_upload_digest(connection: sqlite3.Connection, package_ref: str) -> str | None:
        upload = connection.execute(
            "SELECT status,package_digest FROM package_uploads WHERE upload_id=?",
            (package_ref,),
        ).fetchone()
        if upload is None:  # Existing CLI and locally generated packages have no upload receipt.
            return None
        if upload["status"] != "ready" or not upload["package_digest"]:
            raise PackageAdmissionConflict("resume upload validation before reviewing this package")
        return str(upload["package_digest"])

    def trust_report(
        self, connection: sqlite3.Connection, package_ref: str, artifact: PackageArtifact
    ) -> dict[str, Any]:
        upload_digest = self._ready_upload_digest(connection, package_ref)
        if upload_digest is not None and upload_digest != artifact.digest_sha256:
            raise PackageAdmissionConflict("package bytes disagree with the confirmed upload")
        if not self.require_trust:
            return {}
        return {
            "transport_trust": verify_package_trust(self.state, connection, package_ref, artifact)
        }

    def artifact(self, package_ref: str) -> PackageArtifact:
        _identifier(package_ref)
        with self.state.read_connection() as connection:
            upload_digest = self._ready_upload_digest(connection, package_ref)
        root = self.paths.package_directory
        if root.is_symlink() or not root.is_dir():
            raise PackageAdmissionConflict("package directory is not an owned local directory")
        artifact = inspect_package(root / package_ref)
        if upload_digest is not None and upload_digest != artifact.digest_sha256:
            raise PackageAdmissionConflict("package bytes disagree with the confirmed upload")
        return artifact

    def review(
        self, package_ref: str, *, target_instance_key: str, profile_revision: int
    ) -> dict[str, Any]:
        artifact = self.artifact(package_ref)
        forward_package = (
            _local_forward_package(self.paths, self.state, artifact)
            if artifact.document.get("schema_version") in (5, 6)
            and artifact.document.get("mode") == "return"
            else None
        )
        return_baselines = _forward_baselines(
            self.paths, self.state, artifact, forward_package=forward_package
        )
        with self.state.transaction() as connection:
            trust_report = self.trust_report(connection, package_ref, artifact)
            authority = _authority(connection, target_instance_key, profile_revision)
            connection.execute("SAVEPOINT package_review")
            try:
                report = _facts(
                    connection,
                    artifact,
                    package_ref,
                    target_instance_key,
                    return_baselines=return_baselines,
                    forward_package=forward_package,
                )
            finally:
                connection.execute("ROLLBACK TO package_review")
                connection.execute("RELEASE package_review")
        report.update(
            status="reviewed",
            profile_revision=profile_revision,
            authority_digest=authority,
            **trust_report,
        )
        return report

    def admit(
        self,
        package_ref: str,
        *,
        target_instance_key: str,
        profile_revision: int,
        expected_digest: str,
    ) -> dict[str, Any]:
        artifact = self.artifact(package_ref)
        if artifact.digest_sha256 != expected_digest:
            raise PackageAdmissionConflict("package bytes changed since local review")
        forward_package = (
            _local_forward_package(self.paths, self.state, artifact)
            if artifact.document.get("schema_version") in (5, 6)
            and artifact.document.get("mode") == "return"
            else None
        )
        return_baselines = _forward_baselines(
            self.paths, self.state, artifact, forward_package=forward_package
        )
        with self.state.transaction() as connection:
            trust_report = self.trust_report(connection, package_ref, artifact)
            _authority(connection, target_instance_key, profile_revision)
            report = _facts(
                connection,
                artifact,
                package_ref,
                target_instance_key,
                return_baselines=return_baselines,
                forward_package=forward_package,
            )
        report.update(status="admitted-facts-only", **trust_report)
        return report

    def verify_receipt(
        self, package_ref: str, *, target_instance_key: str, expected_digest: str
    ) -> PackageArtifact:
        artifact = self.artifact(package_ref)
        if artifact.digest_sha256 != expected_digest:
            raise PackageAdmissionConflict("package bytes changed after admission")
        with self.state.read_connection() as connection:
            self.trust_report(connection, package_ref, artifact)
            receipt = connection.execute(
                "SELECT * FROM package_receipts WHERE package_id=?",
                (artifact.document["package_id"],),
            ).fetchone()
        if receipt is None or (
            receipt["digest_sha256"] != expected_digest
            or receipt["target_instance_key"] != target_instance_key
            or artifact.document["recipient"]["instance_key"] != target_instance_key
        ):
            raise PackageAdmissionConflict("package has no matching local receipt")
        return artifact

    def list(self) -> list[dict[str, Any]]:
        with self.state.read_connection() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT package_id,digest_sha256,target_instance_key,package_ref,received_at "
                    "FROM package_receipts ORDER BY received_at DESC LIMIT 100"
                )
            ]

    def plan_review(
        self,
        package_ref: str,
        *,
        target_instance_key: str,
        profile_revision: int,
        include_metadata: bool = True,
        apply_members: bool = False,
        author_credential_refs: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        from gitferry.package_selection import build_package_selection

        report = self.review(
            package_ref, target_instance_key=target_instance_key, profile_revision=profile_revision
        )
        artifact = self.artifact(package_ref)
        if artifact.digest_sha256 != report["digest_sha256"]:
            raise PackageAdmissionConflict("package changed during selection review")
        selection = build_package_selection(
            self.state,
            artifact,
            package_ref,
            include_metadata=include_metadata,
            apply_members=apply_members,
            author_credential_refs=author_credential_refs or {},
            return_baselines=_forward_baselines(self.paths, self.state, artifact),
        )
        report["selection"] = selection
        review_facts = {
            key: report[key]
            for key in (
                "digest_sha256",
                "target_instance_key",
                "profile_revision",
                "authority_digest",
                "selection",
            )
        }
        report["review_digest"] = hashlib.sha256(canonical_json(review_facts).encode()).hexdigest()
        return report

    def prepare_plan(
        self,
        package_ref: str,
        *,
        target_instance_key: str,
        profile_revision: int,
        expected_review_digest: str,
        include_metadata: bool = True,
        apply_members: bool = False,
        author_credential_refs: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        from gitferry.plan_application import parse_plan_request, prepare_transfer_plan
        from gitferry.transfer_plans import PlanService

        guard = transport_writer_lock(self.state) if self.require_trust else nullcontext()
        with guard:
            review = self.plan_review(
                package_ref,
                target_instance_key=target_instance_key,
                profile_revision=profile_revision,
                include_metadata=include_metadata,
                apply_members=apply_members,
                author_credential_refs=author_credential_refs,
            )
            if review["review_digest"] != expected_review_digest:
                raise PackagePlanReviewStale("local package selection changed; review it again")
            selection = review["selection"]
            artifact = self.artifact(package_ref)
            if artifact.document["schema_version"] == 6 and selection.get("no_changes"):
                raise PackageAdmissionConflict("the reviewed return selection contains no changes")
            if any(
                selection[key]
                for key in (
                    "missing_bindings",
                    "missing_credentials",
                    "waiting_parents",
                    "blocked_operations",
                    "return_conflicts",
                )
            ):
                raise PackageAdmissionConflict("local package prerequisites remain unresolved")
            self.verify_receipt(
                package_ref,
                target_instance_key=target_instance_key,
                expected_digest=review["digest_sha256"],
            )
            if artifact.digest_sha256 != review["digest_sha256"]:
                raise PackageAdmissionConflict("package changed after plan review")
            if artifact.document["schema_version"] in (5, 6):
                includes_labels = any(
                    item["kind"] == "label" for item in selection["request"].get("content", [])
                )
                for existing in PlanService(self.state).list():
                    request = existing["document"]["inventory"]["request"]
                    if (
                        request.get("mode") == "return"
                        and request.get("package_digest") == artifact.digest_sha256
                        and request.get("target_instance_key") == target_instance_key
                    ):
                        if artifact.document["schema_version"] == 5:
                            return existing
                        # Recompute dependencies for unconfirmed label plans. PlanService
                        # reuses the saved draft when its current graph has the same digest.
                        current_authority = (
                            not includes_labels
                            and existing["profile_revision"] == profile_revision
                            and existing["evidence_digest"] == review["authority_digest"]
                        )
                        if (
                            existing["status"] == "confirmed" or current_authority
                        ) and parse_plan_request(request) == parse_plan_request(
                            selection["request"]
                        ):
                            return existing
            native_payloads = None
            if artifact.document["schema_version"] in (3, 4):
                native_payloads = [
                    {key: item[key] for key in ("repository", "lfs", "wiki")}
                    for item in artifact.document["repositories"]
                ]
            return prepare_transfer_plan(
                self.state,
                selection["request"],
                expected_profile_revision=profile_revision,
                content_inventory=review["content_inventory"],
                native_payloads=native_payloads,
                reviewed_metadata_return=artifact.document["schema_version"] == 6,
            )


def prepare_operator_plan(
    state: StateStore, paths: RuntimePaths, value: dict[str, Any]
) -> dict[str, Any]:
    """Protect the raw plan entry points as well as the guided package path."""
    from gitferry.plan_application import parse_plan_request, prepare_transfer_plan

    request = parse_plan_request(value)
    if request.package_ref is None:
        return prepare_transfer_plan(state, value)
    if request.package_digest is None:
        raise PackageAdmissionConflict("package plans require a verified package digest")
    with transport_writer_lock(state):
        PackageAdmissions(state, paths, require_trust=True).verify_receipt(
            request.package_ref,
            target_instance_key=request.target_instance_key,
            expected_digest=request.package_digest,
        )
        return prepare_transfer_plan(state, value)
