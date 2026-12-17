"""Compare issue-label relationships by immutable label origins."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from gitferry.application_package import PackageArtifact, PackageError
from gitferry.label_return import (
    confirmed_forward_operation,
    forward_selects_labels,
    label_origin_id,
)
from gitferry.state_codec import canonical_json, now, origin_id
from gitferry.state_store import StateStore
from gitferry.transport import TransportArtifact
from gitferry.transport_state import get_import_observation

RULESET = "gitea-issue-label-origins"


def issue_origin_id(origin: dict[str, Any]) -> str:
    return origin_id(origin["instance_key"], origin["repository"], "issue", origin["global_id"])


def _memberships(document: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {
        issue_origin_id(item["issue_origin"]): sorted(item["label_origins"], key=label_origin_id)
        for item in document.get("label_assignments", [])
    }


def _label_ids(origins: list[dict[str, Any]]) -> list[str]:
    return sorted(label_origin_id(origin) for origin in origins)


def _require_retained_labels(original: list[str], desired: list[str]) -> None:
    if not set(original).issubset(desired):
        raise PackageError("return cannot remove existing issue label assignments")


def _baseline_id(forward_id: str, identifier: str) -> str:
    return "return-assignment-" + hashlib.sha256(f"{forward_id}:{identifier}".encode()).hexdigest()


def build_assignment_returns(
    state: StateStore,
    forward: PackageArtifact,
    forward_metadata: TransportArtifact,
    carrier: dict[str, Any],
    captured: dict[str, Any],
) -> list[dict[str, Any]]:
    if not forward_selects_labels(forward):
        return []
    sender = captured["sender"]["instance_key"]
    original = _memberships(forward.document)
    current = _memberships(carrier)
    captured_forward = {
        issue_origin_id(item["origin"])
        for item in forward_metadata.document["objects"]
        if item["origin"]["object_type"] == "issue"
    }
    rows = []
    for item in captured["objects"]:
        origin = item["origin"]
        if origin["object_type"] != "issue":
            continue
        identifier = issue_origin_id(origin)
        desired = current.get(identifier, [])
        baseline = None
        if identifier in captured_forward:
            baseline = original.get(identifier, [])
            _require_retained_labels(_label_ids(baseline), _label_ids(desired))
            observed = get_import_observation(
                state,
                forward_manifest_id=forward_metadata.document["manifest_id"],
                origin_identifier=identifier,
            )
            if _label_ids(baseline) == _label_ids(desired) and (
                item["comparison"]["current"]["labels"] == observed["labels"]
            ):
                continue
            if baseline:
                confirmation = confirmed_forward_operation(
                    state, forward, sender, origin["repository"], identifier, "assign_issue_labels"
                )
                _check_membership_confirmation(state, sender, origin, baseline, confirmation)
            elif observed["labels"]:
                raise PackageError("forward import has no verified empty issue label assignment")
        elif not desired:
            continue
        rows.append(
            {
                "issue_origin": {
                    key: origin[key]
                    for key in ("instance_key", "repository", "object_type", "global_id")
                },
                "comparison": {
                    "ruleset": RULESET,
                    "ruleset_version": 1,
                    "original_baseline": baseline,
                    "confirmed_import": baseline,
                    "current": desired,
                },
            }
        )
    return rows


def _check_membership_confirmation(
    state: StateStore,
    sender: str,
    issue: dict[str, Any],
    baseline: list[dict[str, Any]],
    confirmation: sqlite3.Row,
) -> None:
    issue_mapping = state.get_object_mapping(issue_origin_id(issue), sender)
    labels = [state.get_object_mapping(identifier, sender) for identifier in _label_ids(baseline)]
    evidence = json.loads(confirmation["evidence_json"]).get("observed_state") or {}
    intent = json.loads(confirmation["intent_json"])
    if (
        issue_mapping.target_repository_scope != issue["repository"]
        or issue_mapping.target_global_id != confirmation["target_global_id"]
        or issue_mapping.target_issue_index != confirmation["target_issue_index"]
        or set(intent["label_origin_ids"]) != set(_label_ids(baseline))
        or any(label.target_repository_scope != issue["repository"] for label in labels)
        or evidence.get("label_ids") != sorted(int(label.target_global_id) for label in labels)
    ):
        raise PackageError("confirmed issue label assignment differs from the verified B replicas")


def admit_assignment_returns(
    connection: sqlite3.Connection, artifact: PackageArtifact, forward: PackageArtifact
) -> None:
    rows = artifact.document.get("return_label_assignments", [])
    if not rows:
        return
    if not forward_selects_labels(forward):
        raise PackageError("issue label relations were outside the forward selection")
    originals = _memberships(forward.document)
    target = artifact.document["recipient"]["instance_key"]
    available = {
        label_origin_id(item["origin"]) for item in artifact.document.get("return_labels", [])
    }
    for row in rows:
        issue = row["issue_origin"]
        identifier = issue_origin_id(issue)
        comparison = row["comparison"]
        original = comparison["original_baseline"]
        desired_ids = _label_ids(comparison["current"])
        if original is not None:
            expected = _label_ids(originals.get(identifier, []))
            if (
                _label_ids(original) != expected
                or _label_ids(comparison["confirmed_import"]) != expected
            ):
                raise PackageError(
                    "issue label assignment differs from the immutable forward baseline"
                )
            _require_retained_labels(expected, desired_ids)
            timestamp = now()
            encoded = canonical_json({"label_origin_ids": expected})
            forward_id = forward.document["package_id"]
            connection.execute(
                "INSERT INTO baselines VALUES (?,?,?,?,?,?,?,?,1,NULL,NULL,?,?) "
                "ON CONFLICT(baseline_id) DO NOTHING",
                (
                    _baseline_id(forward_id, identifier),
                    forward_id,
                    identifier,
                    RULESET,
                    1,
                    encoded,
                    encoded,
                    encoded,
                    timestamp,
                    timestamp,
                ),
            )
        elif identifier in originals:
            raise PackageError("known issue label assignment requires its forward baseline")
        for desired in desired_ids:
            if desired in available:
                continue
            mapping = connection.execute(
                "SELECT target_repository_scope,target_object_type FROM object_mappings "
                "WHERE origin_id=? AND target_instance_key=?",
                (desired, target),
            ).fetchone()
            if mapping is None or tuple(mapping) != (issue["repository"], "label"):
                raise PackageError(
                    "issue assignment references a label outside verified local replicas"
                )


def select_assignment_returns(state: StateStore, document: dict[str, Any]) -> list[dict[str, Any]]:
    content = []
    for row in document.get("return_label_assignments", []):
        issue = row["issue_origin"]
        comparison = row["comparison"]
        identifier = issue_origin_id(issue)
        baseline_id = None
        if comparison["original_baseline"] is not None:
            baseline_id = _baseline_id(document["forward_reference"]["package_id"], identifier)
            try:
                baseline = state.get_baseline(baseline_id)
            except KeyError:
                raise PackageError(
                    "original issue label assignment requires local admission"
                ) from None
            if baseline.baseline != {
                "label_origin_ids": _label_ids(comparison["original_baseline"])
            }:
                raise PackageError("issue label baseline differs from local evidence")
        content.append(
            {
                "kind": "label_assignment",
                "origin_id": identifier,
                "repository": issue["repository"],
                "baseline_id": baseline_id,
                "values": {"label_origin_ids": _label_ids(comparison["current"])},
            }
        )
    return content
