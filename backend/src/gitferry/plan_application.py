"""Build local plans from explicit selections, never from imported execution authority."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gitferry.comment_operations import prepare_comment_operation, resolve_author_binding
from gitferry.git_return import compare_return_refs
from gitferry.git_return_operations import prepare_git_ref_operation
from gitferry.gitea_provisioning import _repository_segments
from gitferry.issue_operations import prepare_issue_operation
from gitferry.metadata_operations import label_name_dependencies, prepare_metadata_operation
from gitferry.provisioning import (
    BundleIntent,
    ProvisioningMember,
    ProvisioningPlan,
    ProvisioningTeam,
    prepare_provisioning_operations,
)
from gitferry.state_store import OperationBlocked, OperationConflict, OperationRecord, StateStore
from gitferry.transfer_plans import PlanConflict, PlanService

Reference = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Text = Annotated[str, Field(min_length=1, max_length=256)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MemberInput(_Input):
    binding_id: Text
    role: Literal["read", "write"]


class TeamInput(_Input):
    origin_id: Text
    name: Text
    permission: Literal["read", "write"]
    members: list[MemberInput] = Field(default_factory=list, max_length=10000)


class BundleInput(_Input):
    member: Text
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size: Annotated[int, Field(gt=0)]


class ReturnComparisonInput(_Input):
    ruleset: Literal["git-refs"]
    ruleset_version: Literal[1]
    original_baseline: dict[str, str]
    confirmed_import: dict[str, str]
    desired: dict[str, str]
    # Persisted plan requests are strict JSON. A list survives model_dump(mode="json")
    # and can therefore be validated again during preflight after a restart.
    protected_refs: list[str] = Field(default_factory=list, max_length=10000)


class RepositoryInput(_Input):
    organization_origin_id: Text | None = None
    organization: Text | None = None
    repository_origin_id: Text
    repository: Text
    teams: list[TeamInput] = Field(default_factory=list, max_length=1000)
    bundle: BundleInput | None = None
    return_comparison: ReturnComparisonInput | None = None
    return_repository_id: Text | None = None
    # Compatibility names emitted by package admission's v5 return selector.
    comparison: ReturnComparisonInput | None = None
    target_repository_id: Text | None = None
    changes: list[dict[str, Any]] = Field(default_factory=list, max_length=10000)
    return_conflicts: list[dict[str, Any]] = Field(default_factory=list, max_length=10000)

    def provisioning(self, target: str) -> ProvisioningPlan:
        if self.organization_origin_id is None or self.organization is None:
            raise PlanConflict("first-import repository requires organization facts")
        return ProvisioningPlan(
            target,
            self.organization_origin_id,
            self.organization,
            self.repository_origin_id,
            self.repository,
            tuple(
                ProvisioningTeam(
                    team.origin_id,
                    team.name,
                    team.permission,
                    tuple(
                        ProvisioningMember(member.binding_id, member.role)
                        for member in team.members
                    ),
                )
                for team in self.teams
            ),
            BundleIntent(**self.bundle.model_dump()) if self.bundle else None,
        )


class AuthorInput(_Input):
    realm_key: Text
    login: Text
    external_id: Text
    ou_path: str


class MetadataInput(_Input):
    origin_id: Text
    repository: Text
    author: AuthorInput
    values: dict[str, Any]
    baseline_id: Text | None = None


class ContentInput(_Input):
    origin_id: Text
    repository: Text
    kind: Literal["label", "label_assignment", "release", "attachment", "release_asset"]
    values: dict[str, Any]
    author: AuthorInput | None = None
    baseline_id: Text | None = None


class PlanRequest(_Input):
    version: Literal[1, 2]
    mode: Literal["first-import", "return"] = "first-import"
    target_instance_key: Reference
    round_key: Text
    package_ref: Reference | None = None
    package_digest: Optional[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = None  # noqa: UP045
    source_limitations: list[Text] = Field(default_factory=list, max_length=1000)
    repositories: list[RepositoryInput] = Field(default_factory=list, max_length=1000)
    metadata: list[MetadataInput] = Field(default_factory=list, max_length=10000)
    content: list[ContentInput] = Field(default_factory=list, max_length=20000)
    author_credential_refs: dict[str, Reference] = Field(default_factory=dict)
    unsupported_items: list[Text] = Field(default_factory=list, max_length=1000)


def parse_plan_request(value: Mapping[str, Any]) -> PlanRequest:
    try:
        parsed = PlanRequest.model_validate(value)
    except ValidationError:
        raise PlanConflict(
            "invalid plan selection; unknown fields and embedded credentials are rejected"
        ) from None
    if len({item.repository for item in parsed.repositories}) != len(parsed.repositories):
        raise PlanConflict("selected repository scopes must be unique")
    origins = [item.origin_id for item in parsed.metadata] + [
        item.origin_id for item in parsed.content if item.kind != "label_assignment"
    ]
    if len(set(origins)) != len(origins):
        raise PlanConflict("selected metadata origins must be unique")
    assignments = [item.origin_id for item in parsed.content if item.kind == "label_assignment"]
    if len(set(assignments)) != len(assignments):
        raise PlanConflict("selected issue label assignments must be unique")
    for repository in [item.repository for item in parsed.repositories] + [
        item.repository for item in parsed.metadata
    ]:
        _repository_segments(repository)
    for repository in [item.repository for item in parsed.content]:
        _repository_segments(repository)
    if any(item.bundle for item in parsed.repositories) and parsed.package_ref is None:
        raise PlanConflict("bundle selections require an owned local package reference")
    if parsed.mode == "return":
        if parsed.version != 2:
            raise PlanConflict("return plans require request version 2")
        if not parsed.repositories or parsed.package_ref is None:
            raise PlanConflict("return plans require selected repositories and an owned package")
        if (parsed.metadata or parsed.content) and parsed.package_digest is None:
            raise PlanConflict("metadata return requires an admitted package digest")
        scopes = {item.repository for item in parsed.repositories}
        if any(item.repository not in scopes for item in parsed.metadata) or any(
            item.repository not in scopes for item in parsed.content
        ):
            raise PlanConflict("return metadata belongs to an unselected repository")
        for selected_repo in parsed.repositories:
            if (selected_repo.return_comparison or selected_repo.comparison) is None or (
                selected_repo.return_repository_id or selected_repo.target_repository_id
            ) is None:
                raise PlanConflict("return repository is missing identity or comparison facts")
    elif parsed.version != 1:
        raise PlanConflict("invalid plan selection; version 2 plans require return mode")
    elif any(
        item.organization_origin_id is None or item.organization is None
        for item in parsed.repositories
    ):
        raise PlanConflict("first-import repository requires organization facts")
    if parsed.package_digest is not None and parsed.package_ref is None:
        raise PlanConflict("package digest requires an owned package reference")
    if parsed.content and parsed.package_ref is None:
        raise PlanConflict("portable content selections require an owned local package")
    return parsed


def _metadata_operation(
    state: StateStore, request: PlanRequest, item: MetadataInput
) -> OperationRecord:
    origin = state.get_origin(item.origin_id)
    if origin.key.object_type not in ("issue", "comment"):
        raise PlanConflict("only issues and normal issue comments are supported metadata")
    author = item.author.model_dump()
    binding = resolve_author_binding(state, author, request.target_instance_key)
    if binding.binding_id not in request.author_credential_refs:
        raise OperationBlocked(
            "selected author requires a local credential reference; no fallback author is permitted"
        )
    kind = origin.key.object_type
    try:
        state.get_object_mapping(origin.id, request.target_instance_key)
        mapped = True
    except KeyError:
        mapped = False
    with state.read_connection() as connection:
        creates = list(
            connection.execute(
                "SELECT operation_id,intent_json,status FROM operations WHERE origin_id=? "
                "AND target_instance_key=? AND operation_type=?",
                (origin.id, request.target_instance_key, f"create_{kind}"),
            )
        )
    if mapped and item.baseline_id is None:
        # Exact initial-import replay uses its confirmed create, not a new origin
        # or a fabricated update baseline. Changed values require an explicit round.
        matching = []
        for row in creates:
            operation = state.get_operation(row["operation_id"])
            expected = (
                operation.intent.get("values")
                if kind == "issue"
                else {"body": operation.intent.get("body")}
            )
            if (
                expected == item.values
                and operation.intent.get("author_binding_id") == binding.binding_id
                and operation.target_repository_scope == item.repository
            ):
                matching.append(operation)
        if len(matching) == 1 and matching[0].status == "confirmed":
            return matching[0]
        raise OperationBlocked("existing metadata requires an explicit baseline for a new change")
    if any(
        row["status"] in ("outcome_unknown", "executing", "conflict", "failed") for row in creates
    ):
        raise OperationBlocked("an earlier metadata create requires reconciliation")
    operation_type = f"update_{kind}" if mapped else f"create_{kind}"
    if kind == "issue":
        return prepare_issue_operation(
            state,
            origin_id=origin.id,
            target_instance_key=request.target_instance_key,
            target_repository_scope=item.repository,
            operation_type=operation_type,
            author=author,
            baseline_id=item.baseline_id,
            values=item.values,
        )
    if set(item.values) != {"body"} or not isinstance(item.values["body"], str):
        raise PlanConflict("normal comments support only text body content")
    expected_body = None
    if mapped:
        if item.baseline_id is None:
            raise OperationBlocked("comment change requires an immutable baseline")
        baseline = state.get_baseline(item.baseline_id)
        if (
            baseline.origin_id != origin.id
            or baseline.ruleset_name != "gitea-issue-comment-body"
            or baseline.ruleset_version != 1
        ):
            raise PlanConflict("comment baseline origin or comparison rules do not match")
        expected_body = baseline.baseline.get("body")
        if not isinstance(expected_body, str):
            raise PlanConflict("comment baseline must contain the original body")
    return prepare_comment_operation(
        state,
        origin_id=origin.id,
        target_instance_key=request.target_instance_key,
        target_repository_scope=item.repository,
        operation_type=operation_type,
        author=author,
        baseline_id=item.baseline_id,
        body=item.values["body"],
        expected_body=expected_body,
    )


def _content_operation(
    state: StateStore, request: PlanRequest, item: ContentInput
) -> OperationRecord:
    origin = state.get_origin(item.origin_id)
    expected_origin_type = "issue" if item.kind == "label_assignment" else item.kind
    if origin.key.object_type != expected_origin_type:
        raise PlanConflict("portable content kind differs from its admitted origin")
    tag_oid = None
    if item.kind == "release":
        if request.mode == "return":
            repository = next(
                repo for repo in request.repositories if repo.repository == item.repository
            )
            comparison = repository.return_comparison or repository.comparison
            ref = f"refs/tags/{item.values['tag_name']}"
            if comparison is None:
                raise PlanConflict("return release has no verified repository comparison")
            tag_oid = comparison.desired.get(ref)
            if tag_oid is None:
                raise PlanConflict("return release requires a verified selected Git tag")
            if item.baseline_id is not None and comparison.original_baseline.get(ref) != tag_oid:
                raise PlanConflict("an existing release cannot change its pinned Git tag")
        if item.author is None:
            raise OperationBlocked("selected release has no explicit author")
        binding = resolve_author_binding(
            state, item.author.model_dump(), request.target_instance_key
        )
        if binding.binding_id not in request.author_credential_refs:
            raise OperationBlocked("release author requires a local credential reference")
    elif item.author is not None:
        raise PlanConflict("only releases carry an author selector")
    if item.kind == "label_assignment":
        return prepare_metadata_operation(
            state,
            origin_id=origin.id,
            target_instance_key=request.target_instance_key,
            target_repository_scope=item.repository,
            operation_type="assign_issue_labels",
            values=item.values,
            baseline_id=item.baseline_id,
        )
    try:
        state.get_object_mapping(origin.id, request.target_instance_key)
        mapped = True
    except KeyError:
        mapped = False
    create_type = {
        "label": "create_label",
        "release": "create_release",
        "attachment": "upload_attachment",
        "release_asset": "upload_release_asset",
    }[item.kind]
    with state.read_connection() as connection:
        prior_creates = list(
            connection.execute(
                "SELECT status FROM operations WHERE origin_id=? "
                "AND target_instance_key=? AND operation_type=?",
                (origin.id, request.target_instance_key, create_type),
            )
        )
    if not mapped and any(
        row["status"] in ("outcome_unknown", "executing", "conflict", "failed")
        for row in prior_creates
    ):
        raise OperationBlocked("earlier portable content create requires reconciliation")
    if mapped and item.baseline_id is None:
        with state.read_connection() as connection:
            rows = connection.execute(
                "SELECT operation_id FROM operations WHERE origin_id=? "
                "AND target_instance_key=? AND operation_type=?",
                (origin.id, request.target_instance_key, create_type),
            ).fetchall()
        if len(rows) != 1:
            raise OperationBlocked("existing portable content requires an explicit baseline")
        operation = state.get_operation(rows[0][0])
        if operation.status != "confirmed":
            raise OperationBlocked("earlier portable content operation needs reconciliation")
        try:
            replay = prepare_metadata_operation(
                state,
                origin_id=origin.id,
                target_instance_key=request.target_instance_key,
                target_repository_scope=item.repository,
                operation_type=create_type,
                values=item.values,
                baseline_id=None,
                author=item.author.model_dump() if item.author else None,
                tag_oid=tag_oid,
            )
        except OperationConflict:
            raise OperationBlocked("portable content differs from the confirmed create") from None
        if replay.operation_id != operation.operation_id or replay.status != "confirmed":
            raise OperationBlocked("earlier portable content operation needs reconciliation")
        return replay
    if item.kind in ("attachment", "release_asset") and mapped:
        raise OperationBlocked("binary asset replacement is not supported")
    operation_type = (
        {"label": "update_label", "release": "update_release"}[item.kind] if mapped else create_type
    )
    return prepare_metadata_operation(
        state,
        origin_id=origin.id,
        target_instance_key=request.target_instance_key,
        target_repository_scope=item.repository,
        operation_type=operation_type,
        values=item.values,
        baseline_id=item.baseline_id,
        author=item.author.model_dump() if item.author else None,
        tag_oid=tag_oid,
    )


def prepare_transfer_plan(
    state: StateStore,
    value: Mapping[str, Any],
    *,
    expected_profile_revision: int | None = None,
    content_inventory: dict[str, Any] | None = None,
    native_payloads: list[dict[str, Any]] | None = None,
    reviewed_metadata_return: bool = False,
) -> dict[str, Any]:
    request = parse_plan_request(value)
    if (
        request.mode == "return"
        and (request.metadata or request.content)
        and not reviewed_metadata_return
    ):
        raise PlanConflict("prepare metadata return through local package review")
    with state.read_connection() as connection:
        profile = connection.execute(
            "SELECT revision FROM connection_profiles WHERE instance_key=?",
            (request.target_instance_key,),
        ).fetchone()
        evidence = connection.execute(
            "SELECT approved_identity FROM connection_checks WHERE instance_key=?",
            (request.target_instance_key,),
        ).fetchone()
    if profile is None or evidence is None or not evidence["approved_identity"]:
        raise PlanConflict("test and locally approve the target connection first")
    if expected_profile_revision is not None and profile["revision"] != expected_profile_revision:
        raise PlanConflict("target profile changed since package selection review")
    digest = hashlib.sha256(evidence["approved_identity"].encode()).hexdigest()
    operations: dict[str, OperationRecord] = {}
    dependencies: dict[str, list[str]] = {}
    return_refs: dict[str, list[str]] = {}
    if request.mode == "return":
        for item in sorted(request.repositories, key=lambda selected: selected.repository):
            comparison = item.return_comparison or item.comparison
            repository_id = item.return_repository_id or item.target_repository_id
            if comparison is None or repository_id is None:
                raise PlanConflict("return repository facts are incomplete")
            try:
                origin = state.get_origin(item.repository_origin_id)
                mapping = state.get_object_mapping(origin.id, request.target_instance_key)
            except KeyError:
                raise PlanConflict(
                    "return repository must have an existing target mapping"
                ) from None
            if (
                origin.key.object_type != "repository"
                or mapping.target_repository_scope != item.repository
                or mapping.target_global_id != repository_id
            ):
                raise PlanConflict("return repository mapping does not match target identity")
            comparison_plan = compare_return_refs(
                comparison.original_baseline,
                comparison.confirmed_import,
                comparison.desired,
                # The package cannot assert the live A state. Operations are
                # prepared against the immutable local baseline and the adapter
                # re-reads A immediately before each write.
                comparison.original_baseline,
                protected_refs=frozenset(comparison.protected_refs),
                is_ancestor=lambda _old, _new: True,
            )
            if comparison_plan.conflicts:
                raise PlanConflict("return ref comparison has conflicts")
            for change in comparison_plan.changes:
                if item.bundle is None:
                    raise PlanConflict("changed return refs require an owned bundle")
                operation = prepare_git_ref_operation(
                    state,
                    origin_id=origin.id,
                    target_instance_key=request.target_instance_key,
                    repository_scope=item.repository,
                    repository_id=repository_id,
                    ref=str(change["ref"]),
                    original_oid=change["old_oid"],
                    desired_oid=str(change["new_oid"]),
                    bundle_member=item.bundle.member,
                    bundle_sha256=item.bundle.sha256,
                    bundle_size=item.bundle.size,
                )
                operations[operation.operation_id] = operation
                dependencies[operation.operation_id] = []
                return_refs.setdefault(item.repository, []).append(operation.operation_id)
        if native_payloads is not None:
            raise PlanConflict("return plans do not provision native payloads")
    else:
        for item in sorted(request.repositories, key=lambda selected: selected.repository):
            prepared, graph = prepare_provisioning_operations(
                state, item.provisioning(request.target_instance_key)
            )
            operations.update({operation.operation_id: operation for operation in prepared})
            dependencies.update(graph)
    if native_payloads is not None:
        from gitferry.native_operations import prepare_native_operations

        by_scope = {entry["repository"]: entry for entry in native_payloads}
        if len(by_scope) != len(native_payloads) or set(by_scope) != {
            item.repository for item in request.repositories
        }:
            raise PlanConflict("native payload selection differs from the selected repositories")
        for item in request.repositories:
            native_prepared, graph = prepare_native_operations(
                state, item.provisioning(request.target_instance_key), by_scope[item.repository]
            )
            operations.update({operation.operation_id: operation for operation in native_prepared})
            dependencies.update(graph)
    for content in sorted(request.content, key=lambda selected: selected.origin_id):
        operation = _content_operation(state, request, content)
        operations[operation.operation_id] = operation
    for metadata in sorted(request.metadata, key=lambda selected: selected.origin_id):
        operation = _metadata_operation(state, request, metadata)
        operations[operation.operation_id] = operation
    creators = {
        operation.origin_id: operation.operation_id
        for operation in operations.values()
        if operation.operation_type
        in (
            "create_organization",
            "create_repository",
            "create_team",
            "create_issue",
            "create_comment",
            "create_label",
            "create_release",
        )
    }
    repositories = {
        operation.target_repository_scope: operation.operation_id
        for operation in operations.values()
        if operation.operation_type == "create_repository"
    }
    if native_payloads is not None:
        from gitferry.native_operations import NATIVE_OPERATION_TYPES

        for operation in operations.values():
            if operation.operation_type in NATIVE_OPERATION_TYPES:
                parent = repositories.get(operation.target_repository_scope)
                if parent:
                    dependencies.setdefault(operation.operation_id, []).append(parent)
            if operation.operation_type == "push_git_bundle":
                dependencies.setdefault(operation.operation_id, []).extend(
                    other.operation_id
                    for other in operations.values()
                    if other.operation_type == "upload_lfs_object"
                    and other.target_repository_scope == operation.target_repository_scope
                )
    release_tags: set[tuple[str, str]] = set()
    release_names: set[tuple[str, str]] = set()
    for operation in operations.values():
        if operation.operation_type not in ("create_release", "update_release"):
            continue
        scope = operation.target_repository_scope
        values = operation.intent["values"]
        tag, name = (scope, values["tag_name"]), (scope, values["name"])
        if tag in release_tags or name in release_names:
            raise PlanConflict("multiple selected releases claim the same repository tag or name")
        release_tags.add(tag)
        release_names.add(name)
    label_moves = label_name_dependencies(list(operations.values()))
    issue_updates = {
        operation.origin_id: operation
        for operation in operations.values()
        if operation.operation_type == "update_issue"
    }
    issue_label_reads: dict[tuple[str, str], list[str]] = {}
    for operation in issue_updates.values():
        for name in operation.intent["expected"]["labels"]:
            issue_label_reads.setdefault((operation.target_repository_scope, name), []).append(
                operation.operation_id
            )
    for operation in operations.values():
        parents = dependencies.setdefault(operation.operation_id, [])
        if operation.operation_id in label_moves:
            parents.append(label_moves[operation.operation_id].operation_id)
        if request.mode == "return" and operation.operation_type != "push_git_ref":
            parents.extend(return_refs.get(operation.target_repository_scope, ()))
        if operation.operation_type in (
            "create_issue",
            "update_issue",
            "create_comment",
            "update_comment",
        ):
            parent_repository = repositories.get(operation.target_repository_scope)
            if parent_repository:
                parents.append(parent_repository)
        if operation.operation_type in (
            "create_label",
            "update_label",
            "create_release",
            "update_release",
            "upload_attachment",
            "upload_release_asset",
            "assign_issue_labels",
        ):
            parent_repository = repositories.get(operation.target_repository_scope)
            if parent_repository:
                parents.append(parent_repository)
        if operation.operation_type == "update_label":
            old_name = operation.intent["expected"]["name"]
            if old_name != operation.intent["values"]["name"]:
                parents.extend(
                    issue_label_reads.get((operation.target_repository_scope, old_name), [])
                )
        if operation.operation_type == "assign_issue_labels":
            updated_issue = issue_updates.get(operation.origin_id)
            if updated_issue:
                parents.append(updated_issue.operation_id)
            issue_creator = creators.get(operation.origin_id)
            if issue_creator:
                if (
                    operations[issue_creator].target_repository_scope
                    != operation.target_repository_scope
                ):
                    raise PlanConflict(
                        "label assignment and selected issue point at different repositories"
                    )
                parents.append(issue_creator)
            else:
                try:
                    issue_mapping = state.get_object_mapping(
                        operation.origin_id, request.target_instance_key
                    )
                except KeyError:
                    raise PlanConflict(
                        "label assignment issue is neither selected nor mapped"
                    ) from None
                if issue_mapping.target_repository_scope != operation.target_repository_scope:
                    raise PlanConflict("label assignment issue belongs to another repository")
            for label_origin in operation.intent["label_origin_ids"]:
                label_creator = creators.get(str(label_origin))
                if label_creator:
                    if (
                        operations[label_creator].target_repository_scope
                        != operation.target_repository_scope
                    ):
                        raise PlanConflict(
                            "label assignment definition belongs to another repository"
                        )
                    parents.append(label_creator)
                else:
                    try:
                        mapping = state.get_object_mapping(
                            str(label_origin), request.target_instance_key
                        )
                    except KeyError:
                        raise PlanConflict(
                            "label assignment definition is neither selected nor mapped"
                        ) from None
                    if mapping.target_repository_scope != operation.target_repository_scope:
                        raise PlanConflict(
                            "label assignment definition belongs to another repository"
                        )
        if operation.operation_type in ("upload_attachment", "upload_release_asset"):
            parent_origin = str(operation.intent["parent_origin_id"])
            parent_operation = creators.get(parent_origin)
            if parent_operation:
                if (
                    operations[parent_operation].target_repository_scope
                    != operation.target_repository_scope
                ):
                    raise PlanConflict("asset and selected parent point at different repositories")
                parents.append(parent_operation)
            else:
                try:
                    parent_mapping = state.get_object_mapping(
                        parent_origin, request.target_instance_key
                    )
                except KeyError:
                    raise PlanConflict(
                        "asset parent is neither selected nor locally mapped"
                    ) from None
                if parent_mapping.target_repository_scope != operation.target_repository_scope:
                    raise PlanConflict("asset parent mapping points at another repository")
        if operation.operation_type in ("create_comment", "update_comment"):
            parent_origin = str(operation.intent["parent_origin_id"])
            parent_operation = creators.get(parent_origin)
            if parent_operation:
                if (
                    operations[parent_operation].target_repository_scope
                    != operation.target_repository_scope
                ):
                    raise PlanConflict(
                        "comment and selected parent point at different repositories"
                    )
                parents.append(parent_operation)
            else:
                try:
                    parent_mapping = state.get_object_mapping(
                        parent_origin, request.target_instance_key
                    )
                    if (
                        parent_mapping.target_repository_scope != operation.target_repository_scope
                        or parent_mapping.target_issue_index is None
                    ):
                        raise PlanConflict("comment parent mapping points at another repository")
                except KeyError:
                    raise PlanConflict(
                        "comment parent is neither selected nor locally mapped"
                    ) from None
    inventory = {
        "request": request.model_dump(mode="json"),
        "included_operations": sorted(
            {operation.operation_type for operation in operations.values()}
        ),
        "inventory_complete": False,
        "content_inventory": content_inventory,
        "limitations": (
            [
                "Return plans support only branch/tag fast-forward changes",
                "Ref deletion and force updates are not supported",
                *(
                    [
                        "Native historical creation timestamps are not restored",
                        "No general exactly-once guarantee or atomic comment PATCH precondition",
                    ]
                    if request.metadata or request.content
                    else []
                ),
            ]
            if request.mode == "return"
            else [
                "Selected explicit inputs only; not a complete remote inventory",
                "Native historical creation timestamps are not restored",
                "No general exactly-once guarantee or atomic comment PATCH precondition",
            ]
        )
        + request.source_limitations,
    }
    native_bytes = 0
    if native_payloads is not None:
        inventory["native_payloads"] = native_payloads
        native_bytes = sum(
            sum(p["size"] for p in item.get("lfs") or [])
            + (item["wiki"]["bundle"]["size"] if item.get("wiki") and item["wiki"]["bundle"] else 0)
            for item in native_payloads
        )
    metadata_bytes = sum(
        int(item.values["size"])
        for item in request.content
        if item.kind in ("attachment", "release_asset")
    )
    required_bytes = (
        3 * native_bytes
        + 2 * metadata_bytes
        + 64 * 1024 * 1024
        + 3 * sum(item.bundle.size for item in request.repositories if item.bundle)
    )
    return PlanService(state).create(
        target_instance_key=request.target_instance_key,
        profile_revision=profile["revision"],
        evidence_digest=digest,
        round_key=request.round_key,
        inventory=inventory,
        operation_ids=list(operations),
        dependencies=dependencies,
        required_bytes=required_bytes,
    )
