"""Build issue/comment return facts from admitted forward data and a current B capture."""

from __future__ import annotations

from typing import Any

from gitferry.state_store import StateStore
from gitferry.transport import ManifestConflict, TransportArtifact
from gitferry.transport_state import _portable_origin, get_import_observation


def build_metadata_return(
    state: StateStore, forward: TransportArtifact, captured: dict[str, Any]
) -> dict[str, Any]:
    """Keep A's baseline, verified B import and current B capture separate."""
    manifest_id = forward.document["manifest_id"]
    try:
        received = state.get_received_manifest(manifest_id)
    except KeyError:
        raise ManifestConflict(
            "metadata return requires a locally received forward manifest"
        ) from None
    sender = captured["sender"]["instance_key"]
    recipient = captured["recipient"]["instance_key"]
    if (
        received["mode"] != "forward"
        or received["digest_sha256"] != forward.digest_sha256
        or received["recipient_instance_key"] != sender
        or received["sender_instance_key"] != recipient
    ):
        raise ManifestConflict("metadata return direction or forward digest differs")
    forward_scopes = {row["repository"] for row in forward.document["selected_repositories"]}
    selected = {row["repository"] for row in captured["selected_repositories"]}
    if not selected or not selected <= forward_scopes:
        raise ManifestConflict(
            "metadata return includes a repository outside the forward selection"
        )
    prior = {_portable_origin(item)[0]: item for item in forward.document["objects"]}
    changes = []
    for item in captured["objects"]:
        identifier, origin = _portable_origin(item)
        sender_replica = next(
            (replica for replica in item["replicas"] if replica["instance_key"] == sender), None
        )
        if sender_replica is None or sender_replica["repository"] not in selected:
            raise ManifestConflict(
                "metadata capture lacks a replica in the selected B repositories"
            )
        previous = prior.get(identifier)
        comparison = item["comparison"]
        if previous is None:
            if (
                origin["instance_key"] != sender
                or origin["repository"] != sender_replica["repository"]
                or origin["global_id"] != sender_replica["global_id"]
            ):
                raise ManifestConflict("unrecognized metadata has no valid B origin")
            comparison = {**comparison, "original_baseline": None, "confirmed_import": None}
        else:
            original = previous["comparison"]
            if origin != previous["origin"] or any(
                comparison[key] != original[key] for key in ("ruleset", "ruleset_version")
            ):
                raise ManifestConflict("captured metadata changed origin or comparison rules")
            mapping = state.get_object_mapping(identifier, sender)
            index_field = (
                "parent_issue_index" if origin["object_type"] == "issue_comment" else "issue_index"
            )
            if (
                mapping.target_repository_scope != sender_replica["repository"]
                or mapping.target_global_id != sender_replica["global_id"]
                or str(mapping.target_issue_index) != sender_replica[index_field]
                or mapping.target_native_created_at != sender_replica.get("native_created_at")
            ):
                raise ManifestConflict("captured metadata differs from the confirmed B replica")
            try:
                imported = get_import_observation(
                    state, forward_manifest_id=manifest_id, origin_identifier=identifier
                )
            except KeyError:
                raise ManifestConflict(
                    "metadata return lacks a confirmed B import observation"
                ) from None
            if comparison["current"] == imported:
                continue
            comparison = {
                **original,
                "confirmed_import": imported,
                "current": comparison["current"],
            }
        changes.append({**item, "comparison": comparison})
    return {
        **captured,
        "mode": "return",
        "forward_reference": {"manifest_id": manifest_id, "digest_sha256": forward.digest_sha256},
        "objects": changes,
    }
