"""Fixed Gitea execution for locally reviewed plans, using the existing journal."""

from __future__ import annotations

import hashlib
import os
import shutil
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

from gitferry.comment_operations import execute_comment_operation, preflight_comment_operation
from gitferry.connection_probe import LocalReferences, probe_connection
from gitferry.connection_profiles import ProfileService
from gitferry.content_inventory import InventoryDocument
from gitferry.gitea_bundles import GitReturnRefDrift
from gitferry.gitea_comments import GiteaCommentClient
from gitferry.gitea_issues import GiteaIssueClient
from gitferry.gitea_provisioning import (
    GiteaProvisioningClient,
    verify_account,
    verify_technical_administrator,
)
from gitferry.identity_observations import require_current_account
from gitferry.issue_operations import execute_issue_operation, preflight_issue_operation
from gitferry.metadata_operations import (
    METADATA_OPERATION_TYPES,
    MetadataApplication,
    label_name_dependencies,
)
from gitferry.native_application import NativePayloadApplication
from gitferry.native_operations import NATIVE_OPERATION_TYPES
from gitferry.operations import OperationExecutor
from gitferry.package_inventory import expected_git_refs, read_inventory
from gitferry.plan_application import PlanRequest, parse_plan_request
from gitferry.plan_diagnostics import PreflightBlocked, PreflightCheck
from gitferry.provisioning import (
    BundleIntent,
    preflight_provisioning_operations,
    provision_selected_repository,
)
from gitferry.runtime import RuntimePaths
from gitferry.state_store import OperationBlocked, OperationRecord, StateStore, TargetConfirmation
from gitferry.transport_state import record_confirmed_metadata_import


class GiteaPlanAdapter:
    """No caller-supplied URLs, credentials, adapters or status overrides in a plan."""

    def __init__(
        self,
        state: StateStore,
        paths: RuntimePaths,
        references: LocalReferences | None = None,
        *,
        require_transport_trust: bool = False,
    ):
        self.state, self.paths = state, paths
        self.require_transport_trust = require_transport_trust
        self.references = references or LocalReferences()
        self.resources = ExitStack()
        self.issues: dict[str, GiteaIssueClient] = {}
        self.comments: dict[str, GiteaCommentClient] = {}
        self.admin: GiteaProvisioningClient | None = None
        self.request: PlanRequest | None = None
        self.preflight_digest: str | None = None
        self.scope: str | None = None
        self.content_inventory: InventoryDocument | None = None
        self.native: NativePayloadApplication | None = None
        self.native_payloads: list[dict[str, Any]] | None = None
        self.metadata_apps: dict[str, MetadataApplication] = {}
        self.forward_package: tuple[str, str] | None = None
        self.forward_metadata: tuple[str, str] | None = None
        self.forward_empty_repositories: frozenset[str] = frozenset()
        # Imported lazily so the existing issue/comment operations remain independent.
        from gitferry.gitea_bundles import GiteaBundlePusher

        self.bundles: GiteaBundlePusher | None = None

    def __enter__(self) -> GiteaPlanAdapter:
        return self

    def __exit__(self, *args: object) -> None:
        self.resources.close()

    def _metadata(self, plan: dict[str, Any]) -> list[OperationRecord]:
        return [
            self.state.get_operation(step["operation_id"])
            for step in plan["operations"]
            if step["operation_type"]
            in ("create_issue", "update_issue", "create_comment", "update_comment")
        ]

    def _portable_content(self, plan: dict[str, Any]) -> list[OperationRecord]:
        return [
            self.state.get_operation(step["operation_id"])
            for step in plan["operations"]
            if step["operation_type"] in METADATA_OPERATION_TYPES
        ]

    def preflight(self, plan: dict[str, Any]) -> None:
        self.check = PreflightCheck.SELECTION
        self.scope = None
        try:
            self._preflight(plan)
        except Exception:
            raise PreflightBlocked(self.check, self.scope) from None

    def _preflight(self, plan: dict[str, Any]) -> None:
        document = plan["document"]
        request = parse_plan_request(document["inventory"]["request"])
        self.request = request
        if request.target_instance_key != plan["target_instance_key"]:
            raise OperationBlocked("plan selection points at another target")
        if request.unsupported_items:
            raise OperationBlocked("selected unsupported contents require a revised selection")
        self.content_inventory = None
        self.native_payloads = None
        self.forward_package = None
        self.forward_metadata = None
        self.forward_empty_repositories = frozenset()
        if self.require_transport_trust and request.package_ref and request.package_digest is None:
            self.check = PreflightCheck.TRANSPORT_TRUST
            raise OperationBlocked("package plans require a verified package digest")
        if request.package_digest is not None:
            from gitferry.package_admission import PackageAdmissions

            if request.package_ref is None:
                raise OperationBlocked("package-bound plan has no local package reference")
            self.check = (
                PreflightCheck.TRANSPORT_TRUST
                if self.require_transport_trust
                else PreflightCheck.SELECTION
            )
            artifact = PackageAdmissions(
                self.state, self.paths, require_trust=self.require_transport_trust
            ).verify_receipt(
                request.package_ref,
                target_instance_key=request.target_instance_key,
                expected_digest=request.package_digest,
            )
            self.check = PreflightCheck.SELECTION
            self.content_inventory = read_inventory(artifact.directory, artifact.document)
            if artifact.document["schema_version"] == 6:
                from gitferry.package_selection import build_package_selection

                if request.mode != "return":
                    raise OperationBlocked("joint return packages require return mode")
                # The receipt binds these immutable ref comparisons to A's
                # forward package at admission. Rebuild the remaining selection
                # from those bytes and local authority, without trusting PlanRequest
                # rows submitted directly to the plan API.
                selection = build_package_selection(
                    self.state,
                    artifact,
                    request.package_ref,
                    include_metadata=bool(request.metadata or request.content),
                    apply_members=False,
                    author_credential_refs=request.author_credential_refs,
                    return_baselines={
                        row["repository"]: row["comparison"]["original_baseline"]
                        for row in artifact.document["repositories"]
                    },
                )
                if (
                    any(
                        selection[field]
                        for field in (
                            "missing_bindings",
                            "missing_credentials",
                            "waiting_parents",
                            "blocked_operations",
                            "return_conflicts",
                        )
                    )
                    or parse_plan_request(selection["request"]) != request
                ):
                    raise OperationBlocked(
                        "planned changes differ from the admitted return selection"
                    )
            if (
                request.mode == "return"
                and (request.metadata or request.content)
                and (
                    artifact.document["schema_version"] != 6
                    or artifact.document["mode"] != "return"
                )
            ):
                raise OperationBlocked("metadata return requires the joint return package")
            self.forward_package = (str(artifact.document["package_id"]), artifact.digest_sha256)
            metadata = artifact.document.get("metadata")
            if request.mode == "first-import" and metadata is not None:
                self.forward_metadata = (metadata["manifest_id"], metadata["digest_sha256"])
            if request.mode == "first-import" and self.content_inventory is not None:
                self.forward_empty_repositories = frozenset(
                    row["repository"]
                    for row in artifact.document["repositories"]
                    if row["bundle"] is None
                    and not expected_git_refs(self.content_inventory, row["repository"])
                )
            if artifact.document["schema_version"] in (3, 4):
                self.native_payloads = [
                    {key: item[key] for key in ("repository", "lfs", "wiki")}
                    for item in artifact.document["repositories"]
                ]
        if document["inventory"].get("native_payloads") != self.native_payloads:
            raise OperationBlocked("native plan facts differ from the admitted package")
        # The estimate is explicit, not a claim about arbitrary Git expansion. A
        # bounded initial import still needs both payload and working space.
        self.check = PreflightCheck.STORAGE
        for directory in {self.paths.package_directory, self.paths.work_directory}:
            if shutil.disk_usage(directory).free < document["required_bytes"]:
                raise OperationBlocked("insufficient local space for the reviewed plan")
        profiles = ProfileService(self.state)
        self.check = PreflightCheck.CONNECTION
        evidence = probe_connection(
            profiles,
            request.target_instance_key,
            expected_revision=plan["profile_revision"],
            references=self.references,
        )
        if evidence["requires_approval"] or evidence["evidence_digest"] != plan["evidence_digest"]:
            raise OperationBlocked("target connection evidence changed; local approval required")
        profile = profiles.get(request.target_instance_key)
        context, ca_digest = self.references.tls(profile.ca_ref)
        if ca_digest != evidence["observed_identity"]["ca_digest"]:
            raise OperationBlocked("local CA reference changed after the connection check")
        token = self.references.token(profile.credential_ref)
        self.admin = self.resources.enter_context(
            GiteaProvisioningClient(
                profile.base_url, username=evidence["login"], token=token, verify=context
            )
        )
        from gitferry.gitea_metadata import GiteaMetadataClient

        technical_metadata = GiteaMetadataClient(
            profile.base_url, username=evidence["login"], token=token, verify=context
        )
        self.resources.enter_context(technical_metadata)
        self.check = PreflightCheck.ADMINISTRATOR
        administrator_id = verify_technical_administrator(
            self.admin.get_authenticated_user(), evidence["login"]
        )
        if str(administrator_id) != evidence["account_id"]:
            raise OperationBlocked("technical account changed since connection approval")
        if request.mode == "return":
            self.check = PreflightCheck.STRUCTURE
            for repository in request.repositories:
                self.scope = repository.repository
                remote = self.admin.find_repository(repository.repository)
                target_id = repository.return_repository_id or repository.target_repository_id
                if remote is None or str(remote.get("id")) != target_id:
                    raise OperationBlocked("return repository identity does not match target")
        else:
            self.check = PreflightCheck.STRUCTURE
            for repository in request.repositories:
                self.scope = repository.repository
                preflight_provisioning_operations(
                    self.state,
                    self.admin,
                    repository.provisioning(request.target_instance_key),
                    references=self.references,
                )
        self.scope = None
        metadata = self._metadata(plan)
        portable_content = self._portable_content(plan)
        # Resolve every actor before any target mutation. A token for the issue
        # author or technical administrator cannot stand in for a comment author.
        for operation in metadata + [
            item
            for item in portable_content
            if item.operation_type in ("create_release", "update_release")
        ]:
            self.scope = operation.target_repository_scope
            self.check = PreflightCheck.AUTHOR_CREDENTIAL
            binding_id = str(operation.intent["author_binding_id"])
            if binding_id in self.issues:
                continue
            binding = self.state.get_identity_binding(binding_id)
            if binding.target_instance_key != request.target_instance_key:
                raise OperationBlocked("selected author binding points at another instance")
            reference = request.author_credential_refs.get(binding_id)
            if reference is None:
                raise OperationBlocked("selected author has no local credential reference")
            author_token = self.references.token(reference)
            issue_client = GiteaIssueClient(
                profile.base_url,
                username=binding.target_login,
                token=author_token,
                verify=context,
            )
            self.resources.callback(issue_client.close)
            self.check = PreflightCheck.AUTHOR_IDENTITY
            account = issue_client.get_authenticated_user()
            verify_account(
                account,
                binding.target_login,
                binding.target_account_id,
            )
            require_current_account(self.state, binding, account, self.references)
            self.issues[binding_id] = issue_client
            self.comments[binding_id] = self.resources.enter_context(
                GiteaCommentClient(
                    profile.base_url,
                    username=binding.target_login,
                    token=author_token,
                    verify=context,
                )
            )
        if self.request.package_ref is None and portable_content:
            raise OperationBlocked("portable content requires an admitted local package")
        package_root = (
            self.paths.package_directory / self.request.package_ref
            if self.request.package_ref
            else self.paths.package_directory
        )
        maximum = int(os.environ.get("GITFERRY_EXPORT_MAX_GIT_BYTES", str(1024**3)))
        if maximum <= 0:
            raise OperationBlocked("metadata payload bound must be positive")
        for operation in portable_content:
            client = technical_metadata
            if operation.operation_type in ("create_release", "update_release"):
                binding_id = str(operation.intent["author_binding_id"])
                author_token = self.references.token(
                    self.request.author_credential_refs[binding_id]
                )
                client = GiteaMetadataClient(
                    profile.base_url,
                    username=self.state.get_identity_binding(binding_id).target_login,
                    token=author_token,
                    verify=context,
                )
                self.resources.enter_context(client)
            self.metadata_apps[operation.operation_id] = MetadataApplication(
                self.state,
                client,
                package_root,
                max_bytes=maximum,
                persist_target_drift=request.mode == "return",
            )
        self.check = PreflightCheck.METADATA
        planned_repositories = {
            operation.target_repository_scope
            for operation in (
                self.state.get_operation(step["operation_id"]) for step in plan["operations"]
            )
            if operation.operation_type == "create_repository"
        }
        planned_parent_scopes = {
            operation.origin_id: operation.target_repository_scope
            for operation in metadata + portable_content
            if operation.operation_type in ("create_issue", "create_comment", "create_release")
        }
        planned_label_scopes = {
            operation.origin_id: operation.target_repository_scope
            for operation in portable_content
            if operation.operation_type == "create_label"
        }
        label_moves = label_name_dependencies(portable_content)
        planned_release_tags = {
            (
                operation.target_repository_scope,
                operation.intent["ref"],
                operation.intent["new_oid"],
            )
            for operation in (
                self.state.get_operation(step["operation_id"]) for step in plan["operations"]
            )
            if operation.operation_type == "push_git_ref"
        }
        for operation in portable_content:
            self.scope = operation.target_repository_scope
            self.check = PreflightCheck.METADATA
            mover = label_moves.get(operation.operation_id)
            if mover is not None and mover.operation_id not in plan["document"]["dependencies"].get(
                operation.operation_id, []
            ):
                raise OperationBlocked("label name reuse requires a newly reviewed plan")
            moving_label_id = (
                self.state.get_object_mapping(
                    mover.origin_id, mover.target_instance_key
                ).target_global_id
                if mover is not None
                else None
            )
            self.metadata_apps[operation.operation_id].preflight(
                operation.operation_id,
                planned_repository=operation.target_repository_scope in planned_repositories,
                planned_parent_scopes=planned_parent_scopes,
                planned_label_scopes=planned_label_scopes,
                vacating_label_id=moving_label_id,
                planned_release_tag=(
                    operation.target_repository_scope,
                    f"refs/tags/{operation.intent.get('values', {}).get('tag_name')}",
                    operation.intent.get("tag_oid"),
                )
                in planned_release_tags,
            )
        planned_labels = {
            (operation.target_repository_scope, operation.intent["values"]["name"])
            for operation in portable_content
            if operation.operation_type == "create_label"
        }
        managed_issue_labels = frozenset(
            operation.origin_id
            for operation in portable_content
            if operation.operation_type == "assign_issue_labels"
        )
        for operation in metadata:
            self._preflight_metadata(
                operation,
                frozenset(planned_parent_scopes),
                frozenset(planned_labels),
                managed_issue_labels,
            )
        if (
            self.native_payloads is not None
            or self.forward_empty_repositories
            or any(repository.bundle for repository in request.repositories)
        ):
            self.check = PreflightCheck.BUNDLE
            self._preflight_bundles(
                plan, profile.base_url, evidence["login"], token, profile.ca_ref, ca_digest
            )
        if self.native_payloads is not None:
            from gitferry.gitea_lfs import GiteaLFSClient
            from gitferry.gitea_wiki import GiteaWikiClient
            from gitferry.provisioning import BundleIntent

            if self.bundles is None:
                raise OperationBlocked("native payloads require bounded Git preflight")
            wiki_client = GiteaWikiClient(
                profile.base_url, username=evidence["login"], token=token, verify=context
            )
            self.resources.enter_context(wiki_client)
            wiki_client.verify_native_settings(
                lfs=any(selected["lfs"] is not None for selected in self.native_payloads)
            )
            maximum = int(os.environ.get("GITFERRY_EXPORT_MAX_GIT_BYTES", str(1024**3)))
            if maximum <= 0:
                raise OperationBlocked("native payload bound must be positive")
            self.native = NativePayloadApplication(
                self.state,
                self.bundles,
                wiki_client,
                lambda scope: GiteaLFSClient(
                    profile.base_url, scope, evidence["login"], token, verify=context
                ),
                max_bytes=maximum,
            )
            by_scope = {r.repository: r for r in request.repositories}
            for selected in self.native_payloads:
                repository = by_scope[selected["repository"]]
                self.native.preflight(
                    selected,
                    BundleIntent(**repository.bundle.model_dump()) if repository.bundle else None,
                )
        self.preflight_digest = plan["digest"]

    def _preflight_metadata(
        self,
        operation: OperationRecord,
        planned_parents: frozenset[str],
        planned_labels: frozenset[tuple[str, str]],
        managed_issue_labels: frozenset[str],
    ) -> None:
        if self.request is None:
            raise OperationBlocked("plan request has not been validated")
        binding_id = str(operation.intent["author_binding_id"])
        client = self.issues[binding_id]
        repository = operation.target_repository_scope
        remote = client.find_repository(repository)
        planned = next(
            (item for item in self.request.repositories if item.repository == repository), None
        )
        if self.request.mode == "return" and (
            planned is None
            or remote is None
            or str(remote.get("id"))
            != (planned.return_repository_id or planned.target_repository_id)
        ):
            raise OperationBlocked("metadata author cannot see the mapped return repository")
        if remote is None:
            if planned is None or not any(
                member.binding_id == binding_id for team in planned.teams for member in team.members
            ):
                raise OperationBlocked(
                    "metadata author needs existing or explicitly planned access"
                )
        elif remote.get("archived") or remote.get("has_issues") is not True:
            raise OperationBlocked("selected repository does not permit issue operations")
        if operation.operation_type in ("create_issue", "update_issue"):
            preflight_issue_operation(
                self.state,
                client,
                operation.operation_id,
                check_labels=operation.origin_id not in managed_issue_labels,
            )
            labels = operation.intent["values"]["labels"]
            if labels:
                if remote is None:
                    if any((repository, label) not in planned_labels for label in labels):
                        raise OperationBlocked(
                            "new repository issue labels need planned label definitions"
                        )
                    return
                unplanned = [label for label in labels if (repository, label) not in planned_labels]
                client.label_ids(repository, unplanned)
        else:
            preflight_comment_operation(
                self.state,
                self.comments[binding_id],
                operation.operation_id,
                planned_parent_origins=planned_parents,
            )

    def _preflight_bundles(
        self,
        plan: dict[str, Any],
        base_url: str,
        username: str,
        token: str,
        ca_ref: str | None,
        ca_digest: str,
    ) -> None:
        from gitferry.gitea_bundles import GiteaBundlePusher

        if self.request is None or self.admin is None:
            raise OperationBlocked("plan request and technical account must be validated first")
        if self.request.package_ref is None:
            raise OperationBlocked("selected bundles require an owned package")
        root = self.paths.package_directory / self.request.package_ref
        if root.is_symlink() or root.resolve().parent != self.paths.package_directory.resolve():
            raise OperationBlocked("package reference leaves the owned package directory")
        ca_file: Path | None = None
        if ca_ref is not None:
            # Copy the already validated CA bytes into an owned temporary file;
            # Git must use exactly the trust material checked by preflight.
            import tempfile

            directory = Path(
                self.resources.enter_context(
                    tempfile.TemporaryDirectory(prefix="plan-ca-", dir=self.paths.work_directory)
                )
            )
            ca_file = directory / "ca.pem"
            value = self.references._read(self.references.cas, ca_ref, secret=False)
            if hashlib.sha256(value).hexdigest() != ca_digest:
                raise OperationBlocked("local CA reference changed before bundle preflight")
            ca_file.write_bytes(value)
        self.bundles = self.resources.enter_context(
            GiteaBundlePusher(
                package_root=root,
                work_root=self.paths.work_directory,
                base_url=base_url,
                username=username,
                token=token,
                ca_file=ca_file,
            )
        )
        for repository in self.request.repositories:
            self.scope = repository.repository
            if repository.bundle:
                from gitferry.provisioning import BundleIntent

                bundle = BundleIntent(**repository.bundle.model_dump())
                imported = self.bundles.preflight(bundle)
                if self.request.mode == "return":
                    refs = self.bundles._local_refs(imported.destination)
                    confirmed_refs: dict[str, str] | None = None
                    for step in plan["operations"]:
                        operation = self.state.get_operation(step["operation_id"])
                        if (
                            operation.operation_type != "push_git_ref"
                            or operation.target_repository_scope != repository.repository
                        ):
                            continue
                        # A confirmed operation is immutable journal evidence. Replaying the
                        # plan must not compare its pre-write baseline to the post-write ref
                        # and misclassify the intended result as fresh target drift.
                        if operation.status == "confirmed":
                            if self.request.metadata or self.request.content:
                                if confirmed_refs is None:
                                    confirmed_refs = self.bundles.read_repository_refs(
                                        repository.repository,
                                        expected_repository_id=str(
                                            operation.intent["repository_id"]
                                        ),
                                    )
                                if (
                                    confirmed_refs.get(operation.intent["ref"])
                                    != operation.intent["new_oid"]
                                ):
                                    raise OperationBlocked("confirmed return ref has since changed")
                            continue
                        if refs.get(operation.intent["ref"]) != operation.intent["new_oid"]:
                            raise OperationBlocked(
                                "return bundle does not contain the intended ref"
                            )
                        ref = str(operation.intent["ref"])
                        protected_refs: set[str] = set()
                        if ref.startswith("refs/heads/") and self.admin.is_branch_protected(
                            repository.repository, ref.removeprefix("refs/heads/")
                        ):
                            protected_refs.add(ref)
                        try:
                            self._preflight_return_ref(
                                operation, repository.repository, protected_refs
                            )
                        except GitReturnRefDrift as exc:
                            self.state.mark_operation_conflict(
                                operation.operation_id,
                                conflict_type="git_target_drift",
                                reason=str(exc),
                                evidence=exc.evidence,
                            )
                            raise
                    continue
                if self.content_inventory is not None and self.bundles._local_refs(
                    imported.destination
                ) != expected_git_refs(self.content_inventory, repository.repository):
                    raise OperationBlocked("Git bundle differs from portable inventory refs")
                if self.admin.find_repository(repository.repository) is not None:
                    confirmed = any(
                        step["operation_type"] == "push_git_bundle"
                        and step["target_repository_scope"] == repository.repository
                        and step["status"] == "confirmed"
                        for step in plan["operations"]
                    )
                    allowed_release_tags = {
                        f"refs/tags/{operation.intent['values']['tag_name']}": (
                            self.metadata_apps[operation.operation_id].client.resolve_git_target(
                                operation.target_repository_scope,
                                str(operation.intent["values"]["target_commitish"]),
                            )
                        )
                        for operation in (
                            self.state.get_operation(step["operation_id"])
                            for step in plan["operations"]
                        )
                        if operation.operation_type == "create_release"
                        and operation.status == "confirmed"
                        and operation.target_repository_scope == repository.repository
                    }
                    self.bundles.check_remote(
                        repository.repository,
                        bundle=bundle,
                        expected_empty=not confirmed,
                        allowed_extra_refs=allowed_release_tags,
                    )

    def _preflight_return_ref(
        self,
        operation: OperationRecord,
        repository: str,
        protected_refs: set[str],
    ) -> None:
        if self.bundles is None:
            raise OperationBlocked("Git return verification requires bundle preflight")
        ref = str(operation.intent["ref"])
        observed_refs = self.bundles.preflight_return_ref(
            repository,
            bundle_member=operation.intent["bundle"]["member"],
            bundle_sha256=operation.intent["bundle"]["sha256"],
            bundle_size=operation.intent["bundle"]["size"],
            expected_repository_id=str(operation.intent["repository_id"]),
            ref=ref,
            expected_old_oid=operation.intent["old_oid"],
            desired_oid=str(operation.intent["new_oid"]),
            protected_refs=protected_refs,
        )
        self.state.record_operation_observation(
            operation.operation_id, {"ref": ref, "object_id": observed_refs.get(ref)}
        )

    def apply(self, plan: dict[str, Any], executor: OperationExecutor) -> None:
        if self.preflight_digest != plan["digest"] or self.request is None or self.admin is None:
            raise OperationBlocked("complete preflight is required before execution")
        if self.request.mode == "return":
            for step in plan["operations"]:
                operation = self.state.get_operation(step["operation_id"])
                if operation.operation_type != "push_git_ref":
                    continue
                target_scope = operation.target_repository_scope

                def remote_write(
                    intent: dict[str, Any], scope: str = target_scope
                ) -> TargetConfirmation:
                    if self.bundles is None or self.admin is None:
                        raise OperationBlocked("return execution requires bundle preflight")
                    ref = str(intent["ref"])
                    protected_refs: set[str] = set()
                    if ref.startswith("refs/heads/") and self.admin.is_branch_protected(
                        scope, ref.removeprefix("refs/heads/")
                    ):
                        protected_refs.add(ref)
                    return self.bundles.push_return_ref(
                        scope,
                        bundle_member=intent["bundle"]["member"],
                        bundle_sha256=intent["bundle"]["sha256"],
                        bundle_size=intent["bundle"]["size"],
                        expected_repository_id=str(intent["repository_id"]),
                        ref=ref,
                        expected_old_oid=intent["old_oid"],
                        desired_oid=str(intent["new_oid"]),
                        protected_refs=protected_refs,
                    )

                result = executor.execute(operation.operation_id, remote_write)
                if result.status != "confirmed":
                    raise OperationBlocked("Git return operation needs local resolution")
        else:
            for repository in self.request.repositories:
                provision_selected_repository(
                    self.state,
                    executor,
                    self.admin,
                    replace(repository.provisioning(self.request.target_instance_key), bundle=None)
                    if self.native is not None
                    else repository.provisioning(self.request.target_instance_key),
                    bundle_pusher=self.bundles,
                    references=self.references,
                )
                if self.native is None:
                    self._record_git_import_observation(repository)
            if self.native is not None:
                for step in plan["operations"]:
                    if step["operation_type"] in NATIVE_OPERATION_TYPES:
                        self.native.apply(self.state.get_operation(step["operation_id"]), executor)
                # Publish ordinary refs only after referenced LFS objects are confirmed.
                for repository in self.request.repositories:
                    provision_selected_repository(
                        self.state,
                        executor,
                        self.admin,
                        repository.provisioning(self.request.target_instance_key),
                        bundle_pusher=self.bundles,
                        references=self.references,
                    )
                    self._record_git_import_observation(repository)
        # PlanService stored the dependency order, independent of input ordering.
        metadata_ids = {item.operation_id for item in self._metadata(plan)}
        content_ids = {item.operation_id for item in self._portable_content(plan)}
        metadata_creates: list[OperationRecord] = []
        issue_labels: dict[str, str] = {}
        for step in plan["operations"]:
            operation = self.state.get_operation(step["operation_id"])
            if operation.operation_id in content_ids:
                result = self.metadata_apps[operation.operation_id].apply(
                    operation.operation_id, executor
                )
                if result.status != "confirmed":
                    raise OperationBlocked("portable content operation needs local resolution")
                if result.operation_type == "assign_issue_labels":
                    issue_labels[result.origin_id] = result.operation_id
                continue
            if operation.operation_id not in metadata_ids:
                continue
            binding_id = str(operation.intent["author_binding_id"])
            if operation.operation_type in ("create_issue", "update_issue"):
                result = execute_issue_operation(
                    self.state, executor, self.issues[binding_id], operation.operation_id
                )
            else:
                result = execute_comment_operation(
                    self.state, executor, self.comments[binding_id], operation.operation_id
                )
            if result.status != "confirmed":
                raise OperationBlocked("metadata operation needs local resolution")
            if result.operation_type in ("create_issue", "create_comment"):
                metadata_creates.append(result)
        if self.forward_metadata is not None:
            manifest_id, digest = self.forward_metadata
            for created in metadata_creates:
                record_confirmed_metadata_import(
                    self.state,
                    forward_manifest_id=manifest_id,
                    forward_digest=digest,
                    operation_id=created.operation_id,
                    label_assignment_operation_id=issue_labels.get(created.origin_id),
                )

    def _record_git_import_observation(self, repository: Any) -> None:
        """Freeze the exact target refs after a confirmed forward bundle import."""

        if (
            repository.bundle is None
            and repository.repository not in self.forward_empty_repositories
        ):
            return
        # Direct/manual plans have no portable forward package to reference on
        # a later return. Their operation evidence remains valid, but there is
        # deliberately no package-scoped import baseline to freeze.
        if self.forward_package is None:
            return
        if self.request is None or self.bundles is None:
            raise OperationBlocked("confirmed Git import lacks its local package evidence")
        package_id, package_digest = self.forward_package
        mapping = self.state.get_object_mapping(
            repository.repository_origin_id, self.request.target_instance_key
        )
        if repository.bundle is None:
            refs = self.bundles.read_repository_refs(
                repository.repository, expected_repository_id=mapping.target_global_id
            )
            # A resume after B gained refs cannot synthesize an earlier empty
            # observation. Leave existing evidence alone or require a new round.
            if refs:
                return
        else:
            self.bundles._verify_repository_id(repository.repository, mapping.target_global_id)
            refs = self.bundles.check_remote(
                repository.repository,
                bundle=BundleIntent(**repository.bundle.model_dump()),
                expected_empty=False,
            )
        self.state.record_git_import_observation(
            forward_package_id=package_id,
            forward_package_digest=package_digest,
            origin_id=repository.repository_origin_id,
            target_instance_key=self.request.target_instance_key,
            target_repository_scope=repository.repository,
            ruleset_name="git-ref-return",
            ruleset_version=1,
            observed=refs,
        )
