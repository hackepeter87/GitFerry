"""Return new attachment and release-asset bytes with their proven parent origins."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from gitferry.application_package import PackageArtifact, PackageError
from gitferry.gitea_metadata import GiteaMetadataClient
from gitferry.label_return import confirmed_forward_operation, verified_definition_observation
from gitferry.state_codec import origin_id
from gitferry.state_store import StateStore
from gitferry.transport_state import _insert_origin, _insert_replica

FLAGS = {"attachment": "include_attachments", "release_asset": "include_release_assets"}


def selected_asset_kinds(forward: PackageArtifact) -> set[str]:
    if forward.document["schema_version"] != 4:
        return set()
    return {kind for kind, flag in FLAGS.items() if forward.document["inventory"][flag]}


def content_origin_id(origin: dict[str, Any]) -> str:
    kind = origin["object_type"]
    return origin_id(
        origin["instance_key"],
        origin["repository"],
        "comment" if kind == "issue_comment" else kind,
        origin["global_id"],
    )


def native_assets(snapshot: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    result = {}
    for repository in snapshot["repositories"]:
        scope = repository["repository"]
        for issue in repository["issues"]:
            for asset in issue["attachments"]:
                result[scope, "attachment", asset["global_id"]] = asset
            for comment in issue["comments"]:
                for asset in comment["attachments"]:
                    result[scope, "attachment", asset["global_id"]] = asset
        for release in repository["releases"]:
            for asset in release["assets"]:
                result[scope, "release_asset", asset["global_id"]] = asset
    return result


def download_asset_member(
    client: GiteaMetadataClient,
    source: dict[str, Any],
    directory: Path,
    item: dict[str, Any],
    remaining: int,
) -> int:
    destination = directory / item["file"]["path"]
    size, digest, media_type = client.download_asset(
        {
            "uuid": source["uuid"],
            "size": source["size"],
            "browser_download_url": source["download_url"],
        },
        destination,
        max_bytes=remaining,
    )
    item["file"].update(size=size, sha256=digest)
    item["media_type"] = media_type.split(";", 1)[0]
    return size


def build_asset_returns(
    state: StateStore,
    forward: PackageArtifact,
    captured: dict[str, Any],
    snapshot: dict[str, Any],
    client: GiteaMetadataClient,
    directory: Path,
    remaining: int,
) -> list[dict[str, Any]]:
    kinds = selected_asset_kinds(forward)
    if not kinds:
        return []
    sender = captured["sender"]["instance_key"]
    prior = {
        content_origin_id(item["origin"]): item
        for item in forward.document["content"]
        if item["kind"] in kinds
    }
    sources = native_assets(snapshot)
    returned = []
    (directory / "assets").mkdir(mode=0o700, exist_ok=True)
    for item in captured["content"]:
        kind = item["kind"]
        if kind not in kinds:
            continue
        origin = item["origin"]
        identifier = content_origin_id(origin)
        original = prior.get(identifier)
        if original is None and (
            origin["instance_key"] != sender or origin["global_id"] != item["source_native_id"]
        ):
            raise PackageError("new asset lacks a B-native origin")
        item["file"]["path"] = f"assets/{identifier}"
        source = sources[item["repository"], kind, item["source_native_id"]]
        remaining -= download_asset_member(client, source, directory, item, remaining)
        if original is None:
            returned.append(item)
            continue
        parent = content_origin_id(item["parent_origin"])
        evidence = confirmed_forward_operation(
            state,
            forward,
            sender,
            item["repository"],
            identifier,
            "upload_attachment" if kind == "attachment" else "upload_release_asset",
        )
        replica = state.get_object_mapping(identifier, sender)
        facts = verified_definition_observation(evidence)
        downloaded = item["file"]
        if (
            parent != content_origin_id(original["parent_origin"])
            or state.get_origin(identifier).key.parent_origin_id != parent
            or replica.target_repository_scope != item["repository"]
            or replica.target_global_id != item["source_native_id"]
            or replica.target_global_id != evidence["target_global_id"]
            or (
                replica.target_native_created_at is not None
                and replica.target_native_created_at != item["source_created_at"]
            )
            or item["name"] != facts["name"]
            or downloaded["size"] != facts["size"]
            or downloaded["sha256"] != facts["sha256"]
        ):
            raise PackageError("existing binary asset was changed on B")
        (directory / downloaded["path"]).unlink()
    return returned


def record_asset_sender_replica(
    connection: sqlite3.Connection, item: dict[str, Any], sender: str
) -> str:
    identifier = _insert_origin(
        connection, {"origin": {**item["origin"], "parent_origin": item["parent_origin"]}}
    )
    _insert_replica(
        connection,
        identifier,
        item["kind"],
        {
            "instance_key": sender,
            "repository": item["repository"],
            "global_id": item["source_native_id"],
            "native_created_at": item["source_created_at"],
        },
    )
    return identifier


def admit_asset_returns(
    connection: sqlite3.Connection, artifact: PackageArtifact, forward: PackageArtifact
) -> list[str]:
    kinds = selected_asset_kinds(forward)
    sender = artifact.document["sender"]["instance_key"]
    returned = []
    for item in artifact.document.get("return_assets", []):
        origin = item["origin"]
        if (
            item["kind"] not in kinds
            or origin["instance_key"] != sender
            or origin["global_id"] != item["source_native_id"]
        ):
            raise PackageError("asset is outside the forward selection or lacks a B-native origin")
        returned.append(record_asset_sender_replica(connection, item, sender))
    return returned


def select_asset_returns(document: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "kind": item["kind"],
            "origin_id": content_origin_id(item["origin"]),
            "repository": item["repository"],
            "baseline_id": None,
            "values": {
                "name": item["name"],
                "media_type": item["media_type"],
                "size": item["file"]["size"],
                "sha256": item["file"]["sha256"],
                "member": item["file"]["path"],
                "parent_origin_id": content_origin_id(item["parent_origin"]),
            },
        }
        for item in document.get("return_assets", [])
    ]
