"""Return Gitea release definitions with verified import and local author evidence."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from gitferry.application_package import PackageArtifact, PackageError
from gitferry.label_return import confirmed_forward_operation, verified_definition_observation
from gitferry.metadata_operations import release_values
from gitferry.state_codec import canonical_json, now, origin_id
from gitferry.state_store import StateStore
from gitferry.transport_state import _insert_origin, _insert_replica

RULESET = "gitea-release-fields"


def forward_selects_releases(forward: PackageArtifact) -> bool:
    return bool(
        forward.document["schema_version"] == 4
        and forward.document["inventory"]["include_releases"]
    )


def release_origin_id(origin: dict[str, Any]) -> str:
    return origin_id(origin["instance_key"], origin["repository"], "release", origin["global_id"])


def release_baseline_id(forward_id: str, identifier: str) -> str:
    return "return-release-" + hashlib.sha256(f"{forward_id}:{identifier}".encode()).hexdigest()


def _forward_releases(forward: PackageArtifact) -> dict[str, dict[str, Any]]:
    return {
        release_origin_id(item["origin"]): item
        for item in forward.document.get("content", [])
        if item["kind"] == "release"
    }


def build_release_returns(
    state: StateStore, forward: PackageArtifact, captured: dict[str, Any]
) -> list[dict[str, Any]]:
    if not forward_selects_releases(forward):
        return []
    sender = captured["sender"]["instance_key"]
    prior = _forward_releases(forward)
    releases = []
    for item in captured["content"]:
        if item["kind"] != "release":
            continue
        origin = item["origin"]
        identifier = release_origin_id(origin)
        original = prior.get(identifier)
        original_values = imported_values = None
        current = release_values(item["values"])
        origin_created_at = item["source_created_at"]
        if original is not None:
            original_values = release_values(original["values"])
            origin_created_at = original["source_created_at"]
            row = confirmed_forward_operation(
                state, forward, sender, item["repository"], identifier, "create_release"
            )
            replica = state.get_object_mapping(identifier, sender)
            if (
                replica.target_repository_scope != item["repository"]
                or replica.target_global_id != item["source_native_id"]
                or replica.target_global_id != row["target_global_id"]
                or (
                    replica.target_native_created_at is not None
                    and replica.target_native_created_at != item["source_created_at"]
                )
            ):
                raise PackageError("release capture differs from the verified B replica")
            binding_id = json.loads(row["intent_json"])["author_binding_id"]
            binding = state.get_identity_binding(binding_id)
            if (
                binding.target_instance_key != sender
                or str(binding.target_account_id) != item["author"]["external_id"]
                or binding.target_login != item["author"]["login"]
            ):
                raise PackageError("release capture author differs from the verified B actor")
            imported_values = release_values(verified_definition_observation(row))
            if current == imported_values:
                continue
        elif origin["instance_key"] != sender or origin["global_id"] != item["source_native_id"]:
            raise PackageError("new release lacks a B-native origin")
        releases.append(
            {
                "origin": origin,
                "source_native_id": item["source_native_id"],
                "source_created_at": item["source_created_at"],
                "origin_created_at": origin_created_at,
                "author": item["author"],
                "comparison": {
                    "ruleset": RULESET,
                    "ruleset_version": 1,
                    "original_baseline": original_values,
                    "confirmed_import": imported_values,
                    "current": current,
                },
            }
        )
    return releases


def record_release_sender_replica(
    connection: sqlite3.Connection, release: dict[str, Any], sender: str
) -> str:
    origin = release["origin"]
    identifier = _insert_origin(connection, {"origin": origin})
    existing = connection.execute(
        "SELECT target_native_created_at FROM object_mappings WHERE origin_id=? "
        "AND target_instance_key=?",
        (identifier, sender),
    ).fetchone()
    created_at = release["source_created_at"]
    # Preserve a missing native timestamp from a previously verified reconciliation.
    if existing is not None and existing[0] is None:
        created_at = None
    _insert_replica(
        connection,
        identifier,
        "release",
        {
            "instance_key": sender,
            "repository": origin["repository"],
            "global_id": release["source_native_id"],
            "native_created_at": created_at,
        },
    )
    return identifier


def admit_release_returns(
    connection: sqlite3.Connection, artifact: PackageArtifact, forward: PackageArtifact
) -> list[str]:
    rows = artifact.document.get("return_releases", [])
    if not rows:
        return []
    if not forward_selects_releases(forward):
        raise PackageError("releases were outside the forward selection")
    sender = artifact.document["sender"]["instance_key"]
    recipient = artifact.document["recipient"]["instance_key"]
    prior = _forward_releases(forward)
    identifiers = []
    for release in rows:
        origin = release["origin"]
        identifier = release_origin_id(origin)
        comparison = release["comparison"]
        original = comparison["original_baseline"]
        imported = comparison["confirmed_import"]
        if identifier in prior:
            local = prior[identifier]
            mapping = connection.execute(
                "SELECT target_repository_scope,target_global_id,target_native_created_at "
                "FROM object_mappings WHERE origin_id=? AND target_instance_key=?",
                (identifier, recipient),
            ).fetchone()
            if (
                original != release_values(local["values"])
                or release["origin_created_at"] != local["source_created_at"]
                or imported is None
                or mapping is None
                or tuple(mapping)
                != (origin["repository"], local["source_native_id"], local["source_created_at"])
            ):
                raise PackageError("release return differs from the immutable A release baseline")
            forward_id = forward.document["package_id"]
            data = canonical_json(original)
            timestamp = now()
            connection.execute(
                "INSERT INTO baselines VALUES (?,?,?,?,?,?,?,?,1,?,?,?,?) "
                "ON CONFLICT(baseline_id) DO NOTHING",
                (
                    release_baseline_id(forward_id, identifier),
                    forward_id,
                    identifier,
                    RULESET,
                    1,
                    data,
                    data,
                    data,
                    release["origin_created_at"],
                    mapping[2],
                    timestamp,
                    timestamp,
                ),
            )
        elif (
            original is not None
            or imported is not None
            or origin["instance_key"] != sender
            or origin["global_id"] != release["source_native_id"]
            or release["origin_created_at"] != release["source_created_at"]
        ):
            raise PackageError("returned release does not establish a B-native origin")
        identifiers.append(record_release_sender_replica(connection, release, sender))
    return identifiers
