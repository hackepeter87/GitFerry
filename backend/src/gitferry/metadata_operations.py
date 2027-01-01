"""Journaled label, release, and asset operations with explicit parent mappings."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

import httpx

from gitferry.application_package import _digest, _file
from gitferry.comment_operations import resolve_author_binding
from gitferry.gitea_metadata import (
    GiteaMetadataClient,
    MetadataTargetConflict,
    ParentKind,
    verify_asset,
    verify_label,
    verify_release,
)
from gitferry.operations import OperationExecutor, RemoteWriteConflict
from gitferry.plan_diagnostics import bounded_observation
from gitferry.state_codec import canonical_json
from gitferry.state_store import (
    ObjectMappingRecord,
    OperationBlocked,
    OperationRecord,
    StateStore,
    TargetConfirmation,
)

METADATA_OPERATION_TYPES = frozenset(
    {
        "create_label",
        "update_label",
        "assign_issue_labels",
        "create_release",
        "update_release",
        "upload_attachment",
        "upload_release_asset",
    }
)


class MetadataTargetDrift(OperationBlocked):
    """Live evidence contradicts the selected metadata write."""

    def __init__(self, reason: str, *, observation: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.observation = bounded_observation(observation) if observation is not None else None


def label_values(value: Mapping[str, Any]) -> dict[str, str]:
    if set(value) != {"name", "color", "description"}:
        raise ValueError("label fields must be name, color and description")
    result = {key: value[key] for key in ("name", "color", "description")}
    if (
        any(not isinstance(item, str) for item in result.values())
        or not result["name"]
        or len(result["name"]) > 255
        or len(result["description"]) > 1024
        or len(result["color"]) != 6
        or any(character not in "0123456789abcdefABCDEF" for character in result["color"])
    ):
        raise ValueError("label fields are invalid")
    result["color"] = result["color"].lower()
    return result


def release_values(value: Mapping[str, Any]) -> dict[str, Any]:
    expected = {"tag_name", "target_commitish", "name", "body", "draft", "prerelease"}
    if set(value) != expected:
        raise ValueError("release fields are incomplete")
    result = dict(value)
    if (
        any(
            not isinstance(result[key], str)
            for key in ("tag_name", "target_commitish", "name", "body")
        )
        or not result["tag_name"]
        or not result["target_commitish"]
        or type(result["draft"]) is not bool
        or type(result["prerelease"]) is not bool
    ):
        raise ValueError("release fields are invalid")
    return result


def asset_values(value: Mapping[str, Any]) -> dict[str, Any]:
    if set(value) != {"name", "size", "sha256", "media_type", "member", "parent_origin_id"}:
        raise ValueError("asset fields are incomplete")
    result = dict(value)
    if (
        not isinstance(result["name"], str)
        or not result["name"]
        or "/" in result["name"]
        or "\\" in result["name"]
        or type(result["size"]) is not int
        or result["size"] < 0
        or not isinstance(result["sha256"], str)
        or len(result["sha256"]) != 64
        or any(character not in "0123456789abcdef" for character in result["sha256"])
        or not isinstance(result["media_type"], str)
        or not result["media_type"]
        or not isinstance(result["member"], str)
        or not isinstance(result["parent_origin_id"], str)
    ):
        raise ValueError("asset fields are invalid")
    return result


def verify_release_target(
    client: GiteaMetadataClient,
    repository: str,
    expected: Mapping[str, Any],
    *,
    allow_missing_tag: bool = False,
    tag_oid: str | None = None,
) -> str:
    desired = tag_oid or client.resolve_git_target(repository, str(expected["target_commitish"]))
    actual = client.tag_target(repository, str(expected["tag_name"]))
    if not (actual is None and allow_missing_tag) and actual != desired:
        raise MetadataTargetConflict("release Git tag points at another target")
    return desired


def verify_unknown_metadata_operation(
    state: StateStore,
    client: GiteaMetadataClient,
    operation_id: str,
    *,
    target_global_id: str,
) -> TargetConfirmation:
    """Read an operator-selected target without changing the journal."""

    operation = state.get_operation(operation_id)
    if operation.operation_type not in METADATA_OPERATION_TYPES:
        raise OperationBlocked("operation is not supported by metadata reconciliation")
    if operation.status != "outcome_unknown":
        raise OperationBlocked("metadata operation is not awaiting reconciliation")
    if not target_global_id.isdigit() or int(target_global_id) < 1:
        raise OperationBlocked("metadata target ID must be a positive native ID")
    try:
        mapped = state.get_object_mapping(operation.origin_id, operation.target_instance_key)
    except KeyError:
        mapped = None
    if mapped is not None and mapped.target_global_id != target_global_id:
        raise OperationBlocked("metadata target ID contradicts the existing mapping")

    kind = operation.operation_type
    scope = operation.target_repository_scope
    intent = operation.intent
    target_issue_index: int | None = None
    observed_state: dict[str, Any] | None = None
    native_created_at = None
    if kind in ("create_label", "update_label"):
        matches = [
            value for value in client.list_labels(scope) if str(value.get("id")) == target_global_id
        ]
        if len(matches) != 1:
            raise OperationBlocked("selected target label is missing or ambiguous")
        verify_label(matches[0], intent["values"])
        observed_state = dict(intent["values"])
    elif kind in ("create_release", "update_release"):
        binding = state.get_identity_binding(intent["author_binding_id"])
        if (
            binding.target_instance_key != operation.target_instance_key
            or binding.target_login != client.authenticated_login
        ):
            raise OperationBlocked("release reconciliation client differs from the author")
        value = client.get_release(scope, target_global_id)
        observed_id = verify_release(
            value,
            intent["values"],
            author_login=binding.target_login,
            author_id=binding.target_account_id,
        )
        timestamp = value.get("created_at")
        if observed_id != target_global_id or (
            mapped is not None
            and mapped.target_native_created_at is not None
            and timestamp != mapped.target_native_created_at
        ):
            raise OperationBlocked("release ID or creation time differs from the verified target")
        verified_tag = verify_release_target(
            client, scope, intent["values"], tag_oid=intent.get("tag_oid")
        )
        observed_state = dict(intent["values"], tag_oid=verified_tag)
        if isinstance(timestamp, str):
            native_created_at = timestamp
    elif kind == "assign_issue_labels":
        issue = state.get_object_mapping(operation.origin_id, operation.target_instance_key)
        if (
            issue.target_repository_scope != scope
            or issue.target_issue_index is None
            or issue.target_global_id != target_global_id
        ):
            raise OperationBlocked("selected issue label target differs from the mapped issue")
        _require_assignment_issue(client, scope, issue.target_issue_index, target_global_id)
        expected_ids = sorted(
            int(state.get_object_mapping(origin, operation.target_instance_key).target_global_id)
            for origin in intent["label_origin_ids"]
        )
        actual = client.list_issue_labels(scope, issue.target_issue_index)
        try:
            actual_ids = sorted(int(value["id"]) for value in actual)
        except (KeyError, TypeError, ValueError):
            raise OperationBlocked("target issue label inventory is invalid") from None
        if actual_ids != expected_ids:
            raise OperationBlocked("target issue labels differ from the uncertain write")
        target_issue_index = issue.target_issue_index
        observed_state = _label_assignment_observation(actual_ids, actual)
    else:
        parent = state.get_object_mapping(intent["parent_origin_id"], operation.target_instance_key)
        parent_kind, parent_id = _asset_parent_location(state, client, operation, parent)
        matches = [
            value
            for value in client.list_assets(scope, parent_kind, parent_id)
            if str(value.get("id")) == target_global_id
        ]
        if len(matches) != 1:
            raise OperationBlocked("selected target asset is missing from the expected parent")
        verify_asset(matches[0], name=intent["name"], size=intent["size"])
        size, digest, _media_type = client.download_asset(
            matches[0], None, max_bytes=intent["size"]
        )
        if (size, digest) != (intent["size"], intent["sha256"]):
            raise OperationBlocked("selected target asset bytes differ from the uncertain write")
        observed_state = {"name": intent["name"], "size": size, "sha256": digest}
        timestamp = matches[0].get("created_at")
        if isinstance(timestamp, str):
            native_created_at = timestamp

    return TargetConfirmation(
        target_global_id, target_issue_index, native_created_at, observed_state
    )


def resolve_unknown_metadata_operation(
    state: StateStore,
    client: GiteaMetadataClient,
    operation_id: str,
    *,
    target_global_id: str,
    evidence: str,
    validate_target: Callable[[sqlite3.Connection], None] | None = None,
) -> OperationRecord:
    operation = state.get_operation(operation_id)
    proof = verify_unknown_metadata_operation(
        state, client, operation_id, target_global_id=target_global_id
    )
    return state.resolve_unknown_operation(
        operation_id,
        target_global_id=proof.target_global_id,
        target_issue_index=proof.target_issue_index,
        observed_intent=operation.intent,
        evidence=evidence,
        observed_state=proof.observed_state,
        target_native_created_at=proof.target_native_created_at,
        validate_plan=validate_target,
    )


def _require_assignment_issue(
    client: GiteaMetadataClient, scope: str, index: int, native_id: str
) -> None:
    issue = client.get_issue(scope, index)
    if str(issue.get("id")) != native_id or issue.get("number") != index:
        raise MetadataTargetDrift("live issue identity differs from the assignment target")


def _asset_parent_location(
    state: StateStore,
    client: GiteaMetadataClient,
    operation: OperationRecord,
    parent: ObjectMappingRecord,
) -> tuple[ParentKind, str]:
    scope = operation.target_repository_scope
    if parent.target_repository_scope != scope:
        raise MetadataTargetDrift("asset parent belongs to another repository")
    key = state.get_origin(parent.origin_id).key
    if key.object_type == "release":
        release = client.get_release(scope, parent.target_global_id)
        if str(release.get("id")) != parent.target_global_id:
            raise MetadataTargetDrift("live release identity differs from the asset parent")
        return "release", parent.target_global_id
    if key.object_type == "issue":
        if parent.target_issue_index is None:
            raise OperationBlocked("mapped issue has no repository index")
        _require_assignment_issue(client, scope, parent.target_issue_index, parent.target_global_id)
        return "issue", str(parent.target_issue_index)
    if key.object_type == "comment" and key.parent_origin_id is not None:
        issue = state.get_object_mapping(key.parent_origin_id, operation.target_instance_key)
        if issue.target_repository_scope != scope or issue.target_issue_index is None:
            raise MetadataTargetDrift("comment's issue mapping differs from the asset repository")
        _require_assignment_issue(client, scope, issue.target_issue_index, issue.target_global_id)
        comments = client.list_issue_comments(scope, issue.target_issue_index)
        if not any(str(comment.get("id")) == parent.target_global_id for comment in comments):
            raise MetadataTargetDrift("live issue does not contain the mapped asset parent comment")
        return "comment", parent.target_global_id
    raise OperationBlocked("asset parent mapping has an unsupported type")


def _label_assignment_observation(
    label_ids: list[int], labels: list[dict[str, Any]]
) -> dict[str, Any]:
    observed: dict[str, Any] = {"label_ids": sorted(label_ids)}
    names = [entry.get("name") for entry in labels]
    if (
        len(names) <= 100
        and all(isinstance(name, str) and 0 < len(name) <= 255 for name in names)
        and len(set(names)) == len(names)
    ):
        observed["labels"] = sorted(cast(str, name) for name in names)
    return observed


def _operation_id(
    operation_type: str,
    origin_id: str,
    target_instance_key: str,
    intent: Mapping[str, Any],
    baseline_id: str | None,
) -> str:
    identity: dict[str, Any] = {
        "origin": origin_id,
        "target": target_instance_key,
        "kind": operation_type,
    }
    if operation_type.startswith("update_") or operation_type == "assign_issue_labels":
        identity.update(intent=intent, baseline_id=baseline_id)
    return operation_type + "-" + hashlib.sha256(canonical_json(identity).encode()).hexdigest()


def prepare_metadata_operation(
    state: StateStore,
    *,
    origin_id: str,
    target_instance_key: str,
    target_repository_scope: str,
    operation_type: str,
    values: Mapping[str, Any],
    baseline_id: str | None = None,
    author: Mapping[str, Any] | None = None,
    tag_oid: str | None = None,
) -> OperationRecord:
    if operation_type not in METADATA_OPERATION_TYPES:
        raise ValueError("unsupported metadata operation")
    if tag_oid is not None and (
        operation_type not in ("create_release", "update_release")
        or len(tag_oid) not in (40, 64)
        or any(character not in "0123456789abcdef" for character in tag_oid)
    ):
        raise ValueError("invalid pinned release tag object")
    origin = state.get_origin(origin_id)
    allowed = {
        "create_label": "label",
        "update_label": "label",
        "assign_issue_labels": "issue",
        "create_release": "release",
        "update_release": "release",
        "upload_attachment": "attachment",
        "upload_release_asset": "release_asset",
    }
    if origin.key.object_type != allowed[operation_type]:
        raise OperationBlocked("metadata operation and origin type differ")
    intent: dict[str, Any]
    mapping_version = 1
    if operation_type in ("create_label", "update_label"):
        intent = {"values": label_values(values)}
        ruleset = "gitea-label-fields"
    elif operation_type in ("create_release", "update_release"):
        intent = {"values": release_values(values)}
        if tag_oid is not None:
            intent["tag_oid"] = tag_oid
        ruleset = "gitea-release-fields"
        if author is None:
            raise OperationBlocked("release operation requires an explicit author binding")
        binding = resolve_author_binding(state, author, target_instance_key)
        intent["author_binding_id"] = binding.binding_id
        mapping_version = binding.mapping_version
    elif operation_type == "assign_issue_labels":
        origins = values.get("label_origin_ids")
        if (
            set(values) != {"label_origin_ids"}
            or not isinstance(origins, list)
            or any(
                not isinstance(item, str) or state.get_origin(item).key.object_type != "label"
                for item in origins
            )
        ):
            raise ValueError("issue label assignment needs explicit label origins")
        if len(set(origins)) != len(origins):
            raise ValueError("issue label origins must be unique")
        intent = {"label_origin_ids": sorted(origins)}
        ruleset = "gitea-issue-label-origins"
    else:
        intent = asset_values(values)
        parent = state.get_origin(intent["parent_origin_id"])
        expected_parents = (
            {"release"} if operation_type == "upload_release_asset" else {"issue", "comment"}
        )
        if (
            parent.key.object_type not in expected_parents
            or origin.key.parent_origin_id != parent.id
        ):
            raise OperationBlocked("asset parent origin is missing or contradictory")
        ruleset = ""
    if operation_type.startswith("update_") or operation_type == "assign_issue_labels":
        if baseline_id is None:
            if operation_type != "assign_issue_labels":
                raise OperationBlocked("metadata changes require an immutable baseline")
            try:
                state.get_object_mapping(origin_id, target_instance_key)
            except KeyError:
                intent["expected"] = {"label_origin_ids": []}
            else:
                intent["expected"] = {"label_origin_ids": []}
                operation_id = _operation_id(
                    operation_type, origin_id, target_instance_key, intent, baseline_id
                )
                try:
                    existing = state.get_operation(operation_id)
                except KeyError:
                    raise OperationBlocked(
                        "existing issue label changes require an immutable baseline"
                    ) from None
                if (
                    existing.status != "confirmed"
                    or existing.target_repository_scope != target_repository_scope
                ):
                    raise OperationBlocked(
                        "existing issue label changes require an immutable baseline"
                    )
                return existing
        else:
            baseline = state.get_baseline(baseline_id)
            if (
                baseline.origin_id != origin_id
                or baseline.ruleset_name != ruleset
                or baseline.ruleset_version != 1
            ):
                raise OperationBlocked("metadata baseline origin or ruleset differs")
            if operation_type == "assign_issue_labels":
                expected_origins = baseline.baseline.get("label_origin_ids")
                if (
                    set(baseline.baseline) != {"label_origin_ids"}
                    or not isinstance(expected_origins, list)
                    or any(
                        not isinstance(item, str)
                        or state.get_origin(item).key.object_type != "label"
                        for item in expected_origins
                    )
                    or len(set(expected_origins)) != len(expected_origins)
                ):
                    raise OperationBlocked("issue label baseline is invalid")
                intent["expected"] = {"label_origin_ids": sorted(expected_origins)}
            else:
                intent["expected"] = baseline.baseline
    return state.prepare_operation(
        operation_id=_operation_id(
            operation_type, origin_id, target_instance_key, intent, baseline_id
        ),
        origin_id=origin_id,
        target_instance_key=target_instance_key,
        target_repository_scope=target_repository_scope,
        operation_type=operation_type,
        mapping_version=mapping_version,
        baseline_id=baseline_id,
        intent=intent,
    )


def label_name_dependencies(operations: list[OperationRecord]) -> dict[str, OperationRecord]:
    """Resolve name reuse to the exact label update that must run first."""
    movers: dict[tuple[str, str], OperationRecord] = {}
    desired: dict[tuple[str, str], OperationRecord] = {}
    for operation in operations:
        if operation.operation_type not in ("create_label", "update_label"):
            continue
        scope = operation.target_repository_scope
        name = operation.intent["values"]["name"]
        if (scope, name) in desired:
            raise OperationBlocked("selected label operations want the same repository name")
        desired[scope, name] = operation
        if operation.operation_type == "update_label":
            old_name = operation.intent["expected"]["name"]
            if old_name != name:
                if (scope, old_name) in movers:
                    raise OperationBlocked(
                        "selected label operations have ambiguous baseline names"
                    )
                movers[scope, old_name] = operation
    return {
        operation.operation_id: movers[key] for key, operation in desired.items() if key in movers
    }


class MetadataApplication:
    def __init__(
        self,
        state: StateStore,
        client: GiteaMetadataClient,
        package_root: Path,
        *,
        max_bytes: int,
        persist_target_drift: bool = False,
    ) -> None:
        self.persist_target_drift = persist_target_drift
        self.state = state
        self.client = client
        self.package_root = package_root
        self.max_bytes = max_bytes

    def _mapping(self, origin_id: str, target: str) -> Any:
        try:
            return self.state.get_object_mapping(origin_id, target)
        except KeyError:
            raise OperationBlocked("required parent or target mapping is missing") from None

    def _labels(self, operation: OperationRecord) -> dict[str, dict[str, Any]]:
        values = self.client.list_labels(operation.target_repository_scope)
        result: dict[str, dict[str, Any]] = {}
        for item in values:
            name = item.get("name")
            if not isinstance(name, str) or name in result:
                raise OperationBlocked("target label names are ambiguous")
            result[name] = item
        return result

    def _assignment_label_ids(
        self,
        operation: OperationRecord,
        planned: Mapping[str, str],
        *,
        planned_repository: bool = False,
    ) -> list[int]:
        scope = operation.target_repository_scope
        mapped_ids = []
        for origin in operation.intent["label_origin_ids"]:
            try:
                mapping = self._mapping(origin, operation.target_instance_key)
            except OperationBlocked:
                if operation.status != "confirmed" and planned.get(origin) == scope:
                    continue
                raise OperationBlocked(
                    "planned issue labels have no target mapping or create"
                ) from None
            if mapping.target_repository_scope != scope:
                raise OperationBlocked("mapped label belongs to another repository")
            mapped_ids.append(int(mapping.target_global_id))
        if mapped_ids and (
            planned_repository
            or not set(mapped_ids) <= {int(item["id"]) for item in self.client.list_labels(scope)}
        ):
            raise MetadataTargetDrift("mapped desired label is missing from the live repository")
        return mapped_ids

    def preflight(
        self,
        operation_id: str,
        *,
        planned_repository: bool = False,
        planned_parent_scopes: Mapping[str, str] | None = None,
        planned_label_scopes: Mapping[str, str] | None = None,
        vacating_label_id: str | None = None,
        planned_release_tag: bool = False,
    ) -> None:
        operation = self.state.get_operation(operation_id)
        try:
            self._check_preconditions(
                operation,
                planned_repository=planned_repository,
                planned_parent_scopes=planned_parent_scopes or {},
                planned_label_scopes=planned_label_scopes or {},
                vacating_label_id=vacating_label_id,
                planned_release_tag=planned_release_tag,
            )
        except MetadataTargetDrift as exc:
            self._record_target_drift(operation, exc)
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            missing = MetadataTargetDrift("mapped metadata target or parent is absent")
            self._record_target_drift(operation, missing)
            raise missing from None

    def _record_target_drift(self, operation: OperationRecord, drift: MetadataTargetDrift) -> None:
        if self.persist_target_drift and operation.status == "prepared":
            self.state.mark_operation_conflict(
                operation.operation_id,
                conflict_type="metadata_target_drift",
                reason=str(drift),
                evidence={
                    "repository": operation.target_repository_scope,
                    "origin_id": operation.origin_id,
                    "write_attempted": False,
                    **({"observed_state": drift.observation} if drift.observation else {}),
                },
            )

    def _check_preconditions(
        self,
        operation: OperationRecord,
        *,
        planned_repository: bool,
        planned_parent_scopes: Mapping[str, str],
        planned_label_scopes: Mapping[str, str],
        vacating_label_id: str | None,
        planned_release_tag: bool,
    ) -> None:
        if operation.status in ("outcome_unknown", "executing", "conflict", "failed"):
            raise OperationBlocked("metadata operation requires reconciliation")
        if operation.operation_type in ("create_label", "update_label"):
            if planned_repository and operation.operation_type == "create_label":
                return
            labels = self._labels(operation)
            occupant = labels.get(operation.intent["values"]["name"])
            occupied = str(occupant.get("id")) if occupant is not None else None
            if operation.operation_type == "create_label" and operation.status != "confirmed":
                if occupied is not None and occupied != vacating_label_id:
                    raise MetadataTargetDrift(
                        "target label name already exists without this mapping"
                    )
                self.state.record_operation_observation(
                    operation.operation_id,
                    {
                        "name": operation.intent["values"]["name"],
                        "seen_in_preflight": occupied is not None,
                    },
                )
                return
            mapping = self._mapping(operation.origin_id, operation.target_instance_key)
            if occupied not in (None, mapping.target_global_id, vacating_label_id):
                raise MetadataTargetDrift("target label name belongs to another label")
            matches = [
                item for item in labels.values() if str(item.get("id")) == mapping.target_global_id
            ]
            expected = (
                operation.intent["values"]
                if operation.status == "confirmed"
                else operation.intent["expected"]
            )
            if len(matches) != 1:
                raise MetadataTargetDrift("mapped target label is missing")
            try:
                verify_label(matches[0], expected)
            except MetadataTargetConflict as exc:
                raise MetadataTargetDrift(
                    "mapped target label differs from the baseline",
                    observation={
                        key: matches[0].get(key) for key in ("name", "color", "description")
                    },
                ) from exc
            self.state.record_operation_observation(
                operation.operation_id,
                {key: matches[0].get(key) for key in ("name", "color", "description")},
            )
            return
        if operation.operation_type in ("create_release", "update_release"):
            binding = self.state.get_identity_binding(operation.intent["author_binding_id"])
            if (
                binding.target_instance_key != operation.target_instance_key
                or binding.target_login != self.client.authenticated_login
            ):
                raise OperationBlocked("release write client differs from the explicit author")
            if planned_repository and operation.operation_type == "create_release":
                return
            releases = self.client.list_releases(operation.target_repository_scope)
            if operation.operation_type == "create_release" and operation.status != "confirmed":
                wanted = operation.intent["values"]
                if any(
                    item.get("tag_name") == wanted["tag_name"] or item.get("name") == wanted["name"]
                    for item in releases
                ):
                    raise MetadataTargetDrift(
                        "target release tag or name already exists without this mapping"
                    )
                try:
                    verify_release_target(
                        self.client,
                        operation.target_repository_scope,
                        wanted,
                        allow_missing_tag=planned_release_tag or "tag_oid" not in operation.intent,
                        tag_oid=operation.intent.get("tag_oid"),
                    )
                except MetadataTargetConflict as exc:
                    raise MetadataTargetDrift(
                        "release tag target cannot be represented safely"
                    ) from exc
                self.state.record_operation_observation(
                    operation.operation_id,
                    bounded_observation(
                        {
                            "tag_name": wanted["tag_name"],
                            "name": wanted["name"],
                            "seen_in_preflight": False,
                        }
                    ),
                )
                return
            mapping = self._mapping(operation.origin_id, operation.target_instance_key)
            value = self.client.get_release(
                operation.target_repository_scope, mapping.target_global_id
            )
            expected = (
                operation.intent["values"]
                if operation.status == "confirmed"
                else operation.intent["expected"]
            )
            if operation.operation_type == "update_release" and operation.status != "confirmed":
                wanted = operation.intent["values"]
                if any(wanted[key] != expected[key] for key in ("tag_name", "target_commitish")):
                    raise OperationBlocked("release tag target changes are not supported")
            try:
                native_id = verify_release(
                    value,
                    expected,
                    author_login=binding.target_login,
                    author_id=binding.target_account_id,
                )
                if native_id != mapping.target_global_id:
                    raise MetadataTargetConflict(
                        "live release ID differs from the expected replica"
                    )
                live_tag = verify_release_target(
                    self.client,
                    operation.target_repository_scope,
                    expected,
                    tag_oid=operation.intent.get("tag_oid"),
                )
                if (
                    mapping.target_native_created_at is not None
                    and value.get("created_at") != mapping.target_native_created_at
                ):
                    raise MetadataTargetConflict("mapped release creation time differs")
            except MetadataTargetConflict as exc:
                raise MetadataTargetDrift(
                    "mapped target release differs from the baseline"
                ) from exc
            self.state.record_operation_observation(
                operation.operation_id,
                bounded_observation(
                    {**{key: value.get(key) for key in expected}, "tag_oid": live_tag}
                ),
            )
            return
        if operation.operation_type == "assign_issue_labels":
            try:
                issue = self._mapping(operation.origin_id, operation.target_instance_key)
            except OperationBlocked:
                if (
                    planned_parent_scopes.get(operation.origin_id)
                    != operation.target_repository_scope
                ):
                    raise
                self._assignment_label_ids(
                    operation, planned_label_scopes, planned_repository=planned_repository
                )
                return
            if (
                issue.target_repository_scope != operation.target_repository_scope
                or issue.target_issue_index is None
            ):
                raise OperationBlocked("mapped issue has no repository index")
            desired_ids = self._assignment_label_ids(operation, planned_label_scopes)
            expected_ids: list[int] = []
            for origin_id in operation.intent["expected"]["label_origin_ids"]:
                mapping = self._mapping(origin_id, operation.target_instance_key)
                if mapping.target_repository_scope != operation.target_repository_scope:
                    raise OperationBlocked("baseline label belongs to another repository")
                expected_ids.append(int(mapping.target_global_id))
            _require_assignment_issue(
                self.client,
                operation.target_repository_scope,
                issue.target_issue_index,
                issue.target_global_id,
            )
            current = self.client.list_issue_labels(
                operation.target_repository_scope, issue.target_issue_index
            )
            try:
                current_ids = sorted(int(item["id"]) for item in current)
            except (KeyError, TypeError, ValueError):
                raise OperationBlocked("target issue label inventory is invalid") from None
            wanted = sorted(desired_ids if operation.status == "confirmed" else expected_ids)
            if current_ids != wanted:
                raise MetadataTargetDrift("mapped target issue labels differ from the baseline")
            self.state.record_operation_observation(
                operation.operation_id,
                bounded_observation(_label_assignment_observation(current_ids, current)),
            )
            return
        intent = operation.intent
        path = _file(self.package_root, intent["member"])
        if _digest(path, limit=intent["size"]) != (intent["size"], intent["sha256"]):
            raise OperationBlocked("asset payload differs from the reviewed digest")
        try:
            parent = self._mapping(intent["parent_origin_id"], operation.target_instance_key)
        except OperationBlocked:
            if (
                planned_parent_scopes.get(intent["parent_origin_id"])
                == operation.target_repository_scope
            ):
                return
            raise
        parent_kind, parent_id = _asset_parent_location(self.state, self.client, operation, parent)
        assets = self.client.list_assets(operation.target_repository_scope, parent_kind, parent_id)
        if operation.status == "confirmed":
            mapping = self._mapping(operation.origin_id, operation.target_instance_key)
            matches = [item for item in assets if str(item.get("id")) == mapping.target_global_id]
            if len(matches) != 1:
                raise OperationBlocked("mapped target asset is missing from its parent")
            try:
                verify_asset(matches[0], name=intent["name"], size=intent["size"])
            except MetadataTargetConflict as exc:
                raise OperationBlocked(
                    f"mapped target {operation.operation_type} metadata differs"
                ) from exc
            try:
                size, digest, _media_type = self.client.download_asset(
                    matches[0], None, max_bytes=intent["size"]
                )
                if (size, digest) != (intent["size"], intent["sha256"]):
                    raise MetadataTargetConflict(
                        "mapped target asset bytes differ from the reviewed payload"
                    )
            except MetadataTargetConflict as exc:
                raise OperationBlocked(
                    f"mapped target {operation.operation_type} bytes differ"
                ) from exc
        elif any(item.get("name") == intent["name"] for item in assets):
            raise MetadataTargetDrift("target parent already has an unmapped asset with this name")
        else:
            self.state.record_operation_observation(
                operation.operation_id,
                bounded_observation(
                    {
                        "name": intent["name"],
                        "parent_kind": parent_kind,
                        "parent_id": parent_id,
                        "seen_in_preflight": False,
                    }
                ),
            )

    def apply(self, operation_id: str, executor: OperationExecutor) -> OperationRecord:
        operation = self.state.get_operation(operation_id)
        if operation.status == "confirmed":
            self.preflight(operation_id)
            return operation
        self.preflight(operation_id)

        def write(_: dict[str, Any]) -> TargetConfirmation:
            scope = operation.target_repository_scope
            kind = operation.operation_type
            if kind == "create_label":
                value = self.client.create_label(scope, operation.intent["values"])
                identifier = verify_label(value, operation.intent["values"])
                return TargetConfirmation(
                    identifier, None, observed_state=operation.intent["values"]
                )
            if kind == "update_label":
                mapping = self._mapping(operation.origin_id, operation.target_instance_key)
                value = self.client.update_label(
                    scope, mapping.target_global_id, operation.intent["values"]
                )
                identifier = verify_label(value, operation.intent["values"])
                return TargetConfirmation(
                    identifier, None, observed_state=operation.intent["values"]
                )
            if kind == "assign_issue_labels":
                issue = self._mapping(operation.origin_id, operation.target_instance_key)
                label_ids = [
                    int(self._mapping(origin, operation.target_instance_key).target_global_id)
                    for origin in operation.intent["label_origin_ids"]
                ]
                if issue.target_issue_index is None:
                    raise OperationBlocked("mapped issue has no repository index")
                if (
                    operation.intent["label_origin_ids"]
                    == operation.intent["expected"]["label_origin_ids"]
                ):
                    values = self.client.list_issue_labels(scope, issue.target_issue_index)
                else:
                    values = self.client.replace_issue_labels(
                        scope, issue.target_issue_index, label_ids
                    )
                if sorted(str(item.get("id")) for item in values) != sorted(map(str, label_ids)):
                    raise OperationBlocked("target issue label assignment differs")
                return TargetConfirmation(
                    issue.target_global_id,
                    issue.target_issue_index,
                    observed_state=_label_assignment_observation(label_ids, values),
                )
            if kind == "create_release":
                binding = self.state.get_identity_binding(operation.intent["author_binding_id"])
                value = self.client.create_release(scope, operation.intent["values"])
                identifier = verify_release(
                    value,
                    operation.intent["values"],
                    author_login=binding.target_login,
                    author_id=binding.target_account_id,
                )
                verify_release_target(
                    self.client,
                    scope,
                    operation.intent["values"],
                    tag_oid=operation.intent.get("tag_oid"),
                )
                created_at = value.get("created_at")
                return TargetConfirmation(
                    identifier,
                    None,
                    created_at if isinstance(created_at, str) else None,
                    operation.intent["values"],
                )
            if kind == "update_release":
                binding = self.state.get_identity_binding(operation.intent["author_binding_id"])
                mapping = self._mapping(operation.origin_id, operation.target_instance_key)
                value = self.client.update_release(
                    scope, mapping.target_global_id, operation.intent["values"]
                )
                identifier = verify_release(
                    value,
                    operation.intent["values"],
                    author_login=binding.target_login,
                    author_id=binding.target_account_id,
                )
                verify_release_target(
                    self.client,
                    scope,
                    operation.intent["values"],
                    tag_oid=operation.intent.get("tag_oid"),
                )
                if (
                    mapping.target_native_created_at is not None
                    and value.get("created_at") != mapping.target_native_created_at
                ):
                    raise MetadataTargetConflict("updated release creation time differs")
                return TargetConfirmation(
                    identifier, None, mapping.target_native_created_at, operation.intent["values"]
                )
            intent = operation.intent
            parent = self._mapping(intent["parent_origin_id"], operation.target_instance_key)
            try:
                parent_kind, parent_id = _asset_parent_location(
                    self.state, self.client, operation, parent
                )
            except MetadataTargetDrift as exc:
                raise RemoteWriteConflict(str(exc), conflict_type="metadata_target_drift") from exc
            value = self.client.upload_asset(
                scope,
                parent_kind,
                parent_id,
                intent["name"],
                _file(self.package_root, intent["member"]),
                intent["media_type"],
            )
            identifier = verify_asset(value, name=intent["name"], size=intent["size"])
            size, digest, _media_type = self.client.download_asset(
                value, None, max_bytes=intent["size"]
            )
            if (size, digest) != (intent["size"], intent["sha256"]):
                raise MetadataTargetConflict(
                    "uploaded asset bytes differ from the reviewed payload"
                )
            created_at = value.get("created_at")
            return TargetConfirmation(
                identifier,
                None,
                created_at if isinstance(created_at, str) else None,
                {"name": intent["name"], "size": size, "sha256": digest},
            )

        return executor.execute(operation_id, write)


__all__ = [
    "METADATA_OPERATION_TYPES",
    "MetadataApplication",
    "prepare_metadata_operation",
    "resolve_unknown_metadata_operation",
]
