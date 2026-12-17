"""Pure admission of an inspected application package into a local plan request.

This module deliberately only reads the package and the local control state.  It does not
register imported origins, create bindings, prepare operations, or contact a remote.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from gitferry.application_package import PackageArtifact, load_package_metadata
from gitferry.asset_return import select_asset_returns
from gitferry.comment_operations import resolve_author_binding
from gitferry.git_return import compare_return_refs
from gitferry.label_assignment_return import select_assignment_returns
from gitferry.label_return import select_label_returns
from gitferry.release_return import release_baseline_id, release_origin_id
from gitferry.state_codec import canonical_json, origin_id
from gitferry.state_store import OperationBlocked, StateStore

_BLOCKED_STATUSES = ("outcome_unknown", "executing", "conflict", "failed")


def _internal_type(value: str) -> str:
    return "comment" if value == "issue_comment" else value


def _origin(value: Mapping[str, Any]) -> str:
    return origin_id(
        str(value["instance_key"]),
        str(value["repository"]),
        _internal_type(str(value["object_type"])),
        str(value["global_id"]),
    )


def _selector(value: Mapping[str, Any]) -> str:
    # Canonical JSON is stable, safe to expose in a diagnostic, and retains every part of
    # the qualified selector (including an empty OU path).
    return canonical_json(
        {key: value[key] for key in ("realm_key", "login", "external_id", "ou_path")}
    )


def _manifest_objects(artifact: PackageArtifact, include: bool) -> list[dict[str, Any]]:
    if not include or artifact.document.get("metadata") is None:
        return []
    return list(load_package_metadata(artifact).document["objects"])


def _parent_key(item: Mapping[str, Any]) -> dict[str, Any] | None:
    origin = item.get("origin", {})
    parent = origin.get("parent_issue_origin")
    return dict(parent) if isinstance(parent, Mapping) else None


def build_package_selection(
    state: StateStore,
    artifact: PackageArtifact,
    package_ref: str,
    *,
    include_metadata: bool,
    apply_members: bool,
    author_credential_refs: dict[str, str],
    return_baselines: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Build a bounded :class:`PlanRequest`-shaped selection and prerequisite report."""

    document = artifact.document
    if document.get("schema_version") in (5, 6) and document.get("mode") == "return":
        return _build_return_selection(
            state,
            artifact,
            package_ref,
            return_baselines,
            author_credential_refs=author_credential_refs,
            include_metadata=include_metadata,
        )
    target = str(document["recipient"]["instance_key"])
    missing_bindings: list[str] = []
    missing_credentials: list[str] = []
    waiting_parents: list[str] = []
    blocked_operations: list[str] = []
    credential_refs: dict[str, str] = {}
    selected_origins: set[str] = set()
    selected_issue_origins: set[str] = set()
    unsupported: list[str] = []
    repositories: list[dict[str, Any]] = []

    def binding_for(author: Mapping[str, Any], *, credential: bool = True) -> str | None:
        qualified = _selector(author)
        try:
            binding = resolve_author_binding(state, author, target)
        except (KeyError, IndexError, OperationBlocked):
            if qualified not in missing_bindings:
                missing_bindings.append(qualified)
            return None
        if credential:
            credential_ref = author_credential_refs.get(binding.binding_id)
            if credential_ref is None:
                if binding.binding_id not in missing_credentials:
                    missing_credentials.append(binding.binding_id)
            else:
                credential_refs[binding.binding_id] = credential_ref
        return binding.binding_id

    for selected in document["repositories"]:
        org = selected["organization"]
        repo_origin = _origin(
            {
                **selected["origin"],
                "repository": selected["repository"],
                "object_type": "repository",
            }
        )
        org_origin = _origin(
            {**org["origin"], "repository": org["name"], "object_type": "organization"}
        )
        selected_origins.update((org_origin, repo_origin))
        teams: list[dict[str, Any]] = []
        for team in selected.get("teams", []):
            team_origin = _origin(
                {**team["origin"], "repository": org["name"], "object_type": "team"}
            )
            selected_origins.add(team_origin)
            members: list[dict[str, str]] = []
            if apply_members:
                for member in team.get("members", []):
                    binding_id = binding_for(member, credential=False)
                    if binding_id is not None:
                        members.append(
                            {
                                "binding_id": binding_id,
                                "role": "write" if team["permission"] == "write" else "read",
                            }
                        )
            teams.append(
                {
                    "origin_id": team_origin,
                    "name": team["name"],
                    "permission": team["permission"],
                    "members": members,
                }
            )
        bundle = selected.get("bundle")
        repositories.append(
            {
                "organization_origin_id": org_origin,
                "organization": org["name"],
                "repository_origin_id": repo_origin,
                "repository": selected["repository"],
                "teams": teams,
                "bundle": (
                    {"member": bundle["path"], "sha256": bundle["sha256"], "size": bundle["size"]}
                    if bundle
                    else None
                ),
            }
        )

    objects = _manifest_objects(artifact, include_metadata)
    metadata: list[dict[str, Any]] = []
    content: list[dict[str, Any]] = []
    portable_content = artifact.document.get("content", []) if include_metadata else []
    assignments = artifact.document.get("label_assignments", []) if include_metadata else []
    manifest_issue_origins = {
        _origin(item["origin"])
        for item in objects
        if _internal_type(str(item.get("origin", {}).get("object_type", ""))) == "issue"
    }
    manifest_label_origins = {
        _origin(item["origin"]) for item in portable_content if item["kind"] == "label"
    }
    for assignment in assignments:
        issue_origin = _origin(assignment["issue_origin"])
        label_origins = {_origin(origin) for origin in assignment["label_origins"]}
        if (
            issue_origin not in manifest_issue_origins
            or not label_origins <= manifest_label_origins
        ):
            raise ValueError("label assignment references content outside the selected package")
        if assignment["issue_origin"]["repository"] != assignment["repository"] or any(
            origin["repository"] != assignment["repository"]
            for origin in assignment["label_origins"]
        ):
            raise ValueError("label assignment crosses repository boundaries")
    assigned_issues = {_origin(item["issue_origin"]) for item in assignments}
    if include_metadata and artifact.document.get("metadata") is not None:
        authors = {
            _origin({**entry["origin"], "object_type": "issue"}): entry["author"]
            for entry in artifact.document["metadata"].get("issue_authors", [])
        }
        for item in objects:
            portable_origin = item.get("origin", {})
            kind = _internal_type(str(portable_origin.get("object_type", "")))
            if kind not in ("issue", "comment"):
                raise ValueError("selected metadata object type is unsupported")
            item_origin = _origin(portable_origin)
            selected_origins.add(item_origin)
            if kind == "issue":
                selected_issue_origins.add(item_origin)
            author = authors.get(item_origin) if kind == "issue" else item.get("author")
            if not isinstance(author, Mapping):
                raise ValueError("selected metadata object has no explicit author")
            binding_for(author)
            comparison = item.get("comparison")
            values = comparison.get("current") if isinstance(comparison, Mapping) else None
            if not isinstance(values, Mapping):
                raise ValueError("selected metadata object has no current comparison values")
            selected_values = dict(values)
            if item_origin in assigned_issues:
                selected_values["labels"] = []
            metadata.append(
                {
                    "origin_id": item_origin,
                    "repository": portable_origin["repository"],
                    "author": dict(author),
                    "values": selected_values,
                    "baseline_id": None,
                }
            )
    selected_origins.update(_origin(item["origin"]) for item in portable_content)
    for item in portable_content:
        portable_origin = item["origin"]
        item_origin = _origin(portable_origin)
        content_item: dict[str, Any] = {
            "origin_id": item_origin,
            "repository": item["repository"],
            "kind": item["kind"],
            "baseline_id": None,
        }
        if item["kind"] in ("label", "release"):
            content_item["values"] = dict(item["values"])
        else:
            parent = item["parent_origin"]
            parent_id = _origin(parent)
            content_item["values"] = {
                "name": item["name"],
                "size": item["file"]["size"],
                "sha256": item["file"]["sha256"],
                "media_type": item["media_type"],
                "member": item["file"]["path"],
                "parent_origin_id": parent_id,
            }
            if parent_id not in selected_origins:
                try:
                    mapping = state.get_object_mapping(parent_id, target)
                except KeyError:
                    if parent_id not in waiting_parents:
                        waiting_parents.append(parent_id)
                else:
                    if mapping.target_repository_scope != item["repository"]:
                        if parent_id not in waiting_parents:
                            waiting_parents.append(parent_id)
        if item["kind"] == "release":
            content_item["author"] = dict(item["author"])
            binding_for(item["author"])
        content.append(content_item)

    for assignment in assignments:
        issue_origin = _origin(assignment["issue_origin"])
        assignment_label_origins = [_origin(origin) for origin in assignment["label_origins"]]
        content.append(
            {
                "origin_id": issue_origin,
                "repository": assignment["repository"],
                "kind": "label_assignment",
                "baseline_id": None,
                "values": {"label_origin_ids": assignment_label_origins},
            }
        )

    for item in objects:
        if _internal_type(str(item.get("origin", {}).get("object_type", ""))) != "comment":
            continue
        parent = _parent_key(item)
        if parent is None:
            continue
        parent_id = _origin({**parent, "object_type": "issue"})
        if parent_id in selected_issue_origins:
            continue
        repository = str(parent["repository"])
        try:
            mapping = state.get_object_mapping(parent_id, target)
        except KeyError:
            if parent_id not in waiting_parents:
                waiting_parents.append(parent_id)
        else:
            if mapping.target_repository_scope != repository or mapping.target_issue_index is None:
                if parent_id not in waiting_parents:
                    waiting_parents.append(parent_id)

    if selected_origins:
        with state.read_connection() as connection:
            rows = connection.execute(
                "SELECT operation_id,origin_id,status FROM operations WHERE target_instance_key=?",
                (target,),
            ).fetchall()
        for row in rows:
            if (
                row["origin_id"] in selected_origins
                and row["status"] in _BLOCKED_STATUSES
                and row["operation_id"] not in blocked_operations
            ):
                blocked_operations.append(row["operation_id"])

    if not include_metadata:
        source_limitations = list(document.get("limitations", []))
        source_limitations.append("issue and comment metadata was explicitly excluded")
    else:
        source_limitations = list(document.get("limitations", []))
    if not apply_members:
        source_limitations.append("team members were explicitly excluded")

    request = {
        "version": 1,
        "target_instance_key": target,
        "round_key": document["transfer_round_id"],
        "package_ref": package_ref,
        "package_digest": artifact.digest_sha256,
        "source_limitations": list(dict.fromkeys(source_limitations)),
        "repositories": repositories,
        "metadata": metadata,
        "content": content,
        "author_credential_refs": credential_refs,
        "unsupported_items": unsupported,
    }
    return {
        "request": request,
        "missing_bindings": missing_bindings,
        "missing_credentials": missing_credentials,
        "waiting_parents": waiting_parents,
        "blocked_operations": blocked_operations,
        "return_conflicts": [],
    }


def _build_return_selection(
    state: StateStore,
    artifact: PackageArtifact,
    package_ref: str,
    return_baselines: Mapping[str, Mapping[str, str]] | None = None,
    *,
    author_credential_refs: Mapping[str, str] | None = None,
    include_metadata: bool = True,
) -> dict[str, Any]:
    """Build a conservative return request; remote ref reads happen during preflight."""
    document = artifact.document
    target = str(document["recipient"]["instance_key"])
    repositories: list[dict[str, Any]] = []
    conflicts: list[dict[str, str]] = []
    has_git_changes = False
    for selected in document["repositories"]:
        origin = selected["origin"]
        repository = selected["repository"]
        origin_identifier = origin_id(
            origin["instance_key"], repository, "repository", origin["global_id"]
        )
        try:
            mapping = state.get_object_mapping(origin_identifier, target)
        except KeyError:
            raise ValueError("return repository has no local target mapping") from None
        if mapping.target_repository_scope != repository:
            raise ValueError("return repository mapping scope conflicts with local state")
        comparison = selected["comparison"]
        local_baseline = (
            dict(return_baselines[repository])
            if return_baselines is not None and repository in return_baselines
            else None
        )
        if local_baseline is None:
            conflicts.append(
                {
                    "ref": "*",
                    "code": "baseline-unavailable",
                    "reason": "immutable forward baseline is not available in local state",
                }
            )
            # Do not use package-provided facts as a fallback for the comparison.
            local_baseline = {}
        elif local_baseline != comparison["original_baseline"]:
            for ref in sorted(set(local_baseline) | set(comparison["original_baseline"])):
                if local_baseline.get(ref) != comparison["original_baseline"].get(ref):
                    conflicts.append(
                        {
                            "ref": ref,
                            "code": "baseline-mismatch",
                            "reason": (
                                "return package baseline differs from immutable local "
                                "forward baseline"
                            ),
                        }
                    )
        plan = compare_return_refs(
            local_baseline,
            comparison["confirmed_import"],
            comparison["desired"],
            local_baseline,
            # Package review cannot prove Git ancestry: it has no live target
            # object graph.  Keep the review focused on immutable A-baseline
            # and supported-ref rules; the bundle preflight performs the
            # authoritative merge-base check immediately before the push.
            is_ancestor=lambda _old, _new: True,
        )
        has_git_changes = has_git_changes or bool(plan.changes)
        conflicts.extend(
            {"ref": item.ref, "code": item.code, "reason": item.reason} for item in plan.conflicts
        )
        bundle = selected.get("bundle")
        repository_item = {
            "repository_origin_id": origin_identifier,
            "repository": repository,
            "return_repository_id": mapping.target_global_id,
            "bundle": (
                {
                    "member": bundle["path"],
                    "size": bundle["size"],
                    "sha256": bundle["sha256"],
                }
                if bundle is not None
                else None
            ),
            "return_comparison": comparison,
        }
        repositories.append(repository_item)
    metadata: list[dict[str, Any]] = []
    missing_bindings: list[str] = []
    missing_credentials: list[str] = []
    waiting_parents: list[str] = []
    blocked_operations: list[str] = []
    credential_refs: dict[str, str] = {}
    content: list[dict[str, Any]] = []
    if document.get("schema_version") == 6 and include_metadata:
        (
            metadata,
            missing_bindings,
            missing_credentials,
            waiting_parents,
            blocked_operations,
            meta_conflicts,
            credential_refs,
        ) = _return_metadata_selection(
            state,
            artifact,
            author_credential_refs or {},
            target,
        )
        conflicts.extend(meta_conflicts)
        content, label_conflicts, label_blocks = select_label_returns(state, document, target)
        content.extend(select_assignment_returns(state, document))
        conflicts.extend(label_conflicts)
        blocked_operations.extend(label_blocks)
        for release in document.get("return_releases", []):
            author = release["author"]
            try:
                binding = resolve_author_binding(state, author, target)
            except (KeyError, OperationBlocked):
                missing_bindings.append(_selector(author))
                continue
            reference = (author_credential_refs or {}).get(binding.binding_id)
            if reference is None:
                missing_credentials.append(binding.binding_id)
                continue
            credential_refs[binding.binding_id] = reference
            identifier = release_origin_id(release["origin"])
            comparison = release["comparison"]
            original = comparison["original_baseline"]
            imported = comparison["confirmed_import"]
            current = comparison["current"]
            baseline_id = None
            if original is not None:
                baseline_id = release_baseline_id(
                    document["forward_reference"]["package_id"], identifier
                )
                try:
                    baseline = state.get_baseline(baseline_id)
                except KeyError:
                    conflicts.append(
                        {
                            "ref": identifier,
                            "code": "baseline-unavailable",
                            "reason": "original release baseline requires local admission",
                        }
                    )
                    continue
                if baseline.baseline != original:
                    conflicts.append(
                        {
                            "ref": identifier,
                            "code": "baseline-mismatch",
                            "reason": "original release baseline differs from local evidence",
                        }
                    )
                    continue
                current = {
                    key: value if value != imported[key] else original[key]
                    for key, value in current.items()
                }
                if current == original:
                    continue
                if any(current[key] != original[key] for key in ("tag_name", "target_commitish")):
                    conflicts.append(
                        {
                            "ref": identifier,
                            "code": "release-target-changed",
                            "reason": "an existing release cannot change its tag or target",
                        }
                    )
                    continue
            content.append(
                {
                    "kind": "release",
                    "origin_id": identifier,
                    "repository": release["origin"]["repository"],
                    "baseline_id": baseline_id,
                    "values": current,
                    "author": author,
                }
            )
        content.extend(select_asset_returns(document))
    selected_portable_content = {
        item["origin_id"]
        for item in content
        if item["kind"] in ("release", "attachment", "release_asset")
    }
    if selected_portable_content:
        with state.read_connection() as connection:
            blocked_operations.extend(
                str(row["operation_id"])
                for row in connection.execute(
                    "SELECT operation_id,origin_id FROM operations WHERE target_instance_key=? "
                    "AND operation_type IN ('create_release','update_release',"
                    "'upload_attachment','upload_release_asset') "
                    "AND status IN ('outcome_unknown','executing','conflict','failed')",
                    (target,),
                )
                if row["origin_id"] in selected_portable_content
            )
    request = {
        "version": 2,
        "mode": "return",
        "target_instance_key": target,
        "round_key": document["transfer_round_id"],
        "package_ref": package_ref,
        "package_digest": artifact.digest_sha256,
        "repositories": repositories,
        "metadata": metadata,
        "content": content,
        "author_credential_refs": credential_refs if document.get("schema_version") == 6 else {},
        # Package limitations remain visible in the admission review, but they
        # are not selected content. Only an actual unsupported selection may
        # block plan execution.
        "unsupported_items": [],
    }
    result = {
        "request": request,
        "missing_bindings": missing_bindings,
        "missing_credentials": missing_credentials,
        "waiting_parents": waiting_parents,
        "blocked_operations": blocked_operations,
        "return_conflicts": conflicts,
        "remote_preflight_required": True,
    }
    if document.get("schema_version") == 6:
        result["no_changes"] = not (
            has_git_changes
            or metadata
            or content
            or missing_bindings
            or missing_credentials
            or waiting_parents
            or blocked_operations
            or conflicts
        )
    return result


def _return_metadata_selection(
    state: StateStore,
    artifact: PackageArtifact,
    author_credential_refs: Mapping[str, str],
    target: str,
) -> tuple[
    list[dict[str, Any]],
    list[str],
    list[str],
    list[str],
    list[str],
    list[dict[str, str]],
    dict[str, str],
]:
    """Select only metadata changes grounded in the local A baseline and B import."""
    from gitferry.comment_operations import resolve_author_binding

    metadata_artifact = load_package_metadata(artifact)
    manifest = metadata_artifact.document
    document = artifact.document
    sender = str(document["sender"]["instance_key"])
    forward_package_id = str(document["forward_reference"]["package_id"])
    issue_authors = {
        _origin(entry["origin"]): entry["author"]
        for entry in document["metadata"].get("issue_authors", [])
    }
    objects = list(manifest["objects"])
    selected_ids = {_origin(item["origin"]) for item in objects}
    managed_labels = {
        _origin(row["issue_origin"]) for row in document.get("return_label_assignments", [])
    }
    planned_issue_ids: set[str] = set()
    rows: list[dict[str, Any]] = []
    conflicts: list[dict[str, str]] = []
    missing_bindings: list[str] = []
    missing_credentials: list[str] = []
    waiting_parents: list[str] = []
    blocked_operations: list[str] = []
    credential_refs: dict[str, str] = {}

    def conflict(identifier: str, reason: str) -> None:
        conflicts.append({"ref": identifier, "code": "metadata-conflict", "reason": reason})

    for item in sorted(
        objects, key=lambda value: value["origin"]["object_type"] == "issue_comment"
    ):
        origin = item["origin"]
        identifier = _origin(origin)
        kind = "comment" if origin["object_type"] == "issue_comment" else "issue"
        comparison = item["comparison"]
        current = comparison["current"]
        original = comparison["original_baseline"]
        imported = comparison["confirmed_import"]

        # Any object captured in the forward transfer has an immutable baseline
        # and must update its existing local replica, regardless of original realm.
        # A missing binding is not permission to recreate an object by matching text.
        baseline_id: str | None = None
        desired: dict[str, Any]
        if original is not None:
            try:
                mapping = state.get_object_mapping(identifier, target)
            except KeyError:
                conflict(identifier, "forward metadata has no verified local replica")
                continue
            if mapping.target_repository_scope != origin["repository"]:
                conflict(identifier, "forward metadata replica is bound to another repository")
                continue
            baseline_id = (
                "capture-" + hashlib.sha256((forward_package_id + identifier).encode()).hexdigest()
            )
            try:
                baseline = state.get_baseline(baseline_id)
            except KeyError:
                conflict(identifier, "immutable A metadata baseline is unavailable")
                continue
            if original is None or baseline.baseline != original:
                conflict(identifier, "return metadata differs from immutable A baseline")
                continue
            if imported is None:
                conflict(identifier, "return metadata has no confirmed B import state")
                continue
            changed = {key for key, value in current.items() if imported.get(key) != value}
            if identifier in managed_labels:
                changed.discard("labels")
            if not changed:
                continue
            if kind == "issue" and "labels" in changed:
                conflict(identifier, "issue label changes require explicit label assignments")
                continue
            desired = dict(original)
            desired.update({key: current[key] for key in changed})
        else:
            if origin["instance_key"] != sender or imported is not None:
                conflict(identifier, "new metadata origin is not a valid B-born object")
                continue
            if origin["instance_key"] == target:
                conflict(identifier, "A-origin metadata has no immutable forward baseline")
                continue
            if kind == "issue" and current.get("labels"):
                if identifier not in managed_labels:
                    conflict(identifier, "B-born issue labels require explicit label assignments")
                    continue
                current = {**current, "labels": []}
            try:
                mapping = state.get_object_mapping(identifier, target)
            except KeyError:
                desired = dict(current)
            else:
                if mapping.target_repository_scope != origin["repository"]:
                    conflict(identifier, "B-origin metadata replica is bound to another repository")
                    continue
                # The exact create intent is replay-safe in the operations layer.
                # Do not invent a baseline merely because a prior copy exists.
                desired = dict(current)

        if kind == "comment":
            parent = origin["parent_issue_origin"]
            parent_id = _origin({**parent, "object_type": "issue"})
            if parent_id not in planned_issue_ids:
                try:
                    parent_mapping = state.get_object_mapping(parent_id, target)
                except KeyError:
                    if parent_id not in waiting_parents:
                        waiting_parents.append(parent_id)
                    continue
                if (
                    parent_mapping.target_repository_scope != origin["repository"]
                    or parent_mapping.target_issue_index is None
                ):
                    if parent_id not in waiting_parents:
                        waiting_parents.append(parent_id)
                    continue

        author = item.get("author") if kind == "comment" else issue_authors.get(identifier)
        if not isinstance(author, Mapping):
            conflict(identifier, "metadata change has no explicit qualified author")
            continue
        selector = canonical_json(
            {key: author[key] for key in ("realm_key", "login", "external_id", "ou_path")}
        )
        try:
            binding = resolve_author_binding(state, author, target)
        except (KeyError, IndexError, OperationBlocked):
            if selector not in missing_bindings:
                missing_bindings.append(selector)
            continue
        credential_ref = author_credential_refs.get(binding.binding_id)
        if credential_ref is None:
            if binding.binding_id not in missing_credentials:
                missing_credentials.append(binding.binding_id)
            continue
        credential_refs[binding.binding_id] = credential_ref

        rows.append(
            {
                "origin_id": identifier,
                "repository": origin["repository"],
                "author": dict(author),
                "values": desired,
                "baseline_id": baseline_id,
            }
        )
        if kind == "issue":
            planned_issue_ids.add(identifier)

    with state.read_connection() as connection:
        for row in connection.execute(
            "SELECT operation_id,origin_id,status FROM operations WHERE target_instance_key=?",
            (target,),
        ):
            if row["origin_id"] in selected_ids and row["status"] in _BLOCKED_STATUSES:
                blocked_operations.append(str(row["operation_id"]))
    # Keep one local credential mapping in the request only for bindings actually selected.
    # The return-plan consumer resolves these bindings; the actual secret remains local.
    return (
        rows,
        missing_bindings,
        missing_credentials,
        waiting_parents,
        blocked_operations,
        conflicts,
        credential_refs,
    )
