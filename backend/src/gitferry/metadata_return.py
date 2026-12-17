"""Build issue/comment return facts from admitted forward data and a current B capture."""

from __future__ import annotations

from typing import Any

from gitferry.state_store import StateStore
from gitferry.transport import ManifestConflict, TransportArtifact
from gitferry.transport_state import _parent_origin_id, _portable_origin, get_import_observation


def _replica(item: dict[str, Any], instance: str) -> dict[str, Any] | None:
    return next((row for row in item["replicas"] if row["instance_key"] == instance), None)


def build_metadata_return(
    state: StateStore,
    forward: TransportArtifact,
    captured: dict[str, Any],
    *,
    include_parent_facts: bool = False,
    include_origins: frozenset[str] = frozenset(),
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
    items = {_portable_origin(item)[0]: item for item in captured["objects"]}
    if len(items) != len(captured["objects"]):
        raise ManifestConflict("metadata capture repeats an origin")
    facts: dict[str, dict[str, Any]] = {}
    selected_ids: set[str] = set()
    for identifier, item in items.items():
        origin = item["origin"]
        scope = origin["repository"]
        sender_replica = _replica(item, sender)
        if sender_replica is None or scope not in selected or sender_replica["repository"] != scope:
            raise ManifestConflict(
                "metadata capture lacks a replica in the selected B repositories"
            )
        parent_id = _parent_origin_id(origin)
        if parent_id is not None:
            if parent_id in items:
                parent = _replica(items[parent_id], sender) or {}
                parent_scope, parent_index = parent.get("repository"), parent.get("issue_index")
            else:
                try:
                    parent_mapping = state.get_object_mapping(parent_id, sender)
                except KeyError:
                    raise ManifestConflict("comment has no known B parent replica") from None
                parent_scope = parent_mapping.target_repository_scope
                parent_index = str(parent_mapping.target_issue_index)
            if parent_scope != scope or parent_index != sender_replica["parent_issue_index"]:
                raise ManifestConflict("comment does not belong to the selected B parent")
        previous = prior.get(identifier)
        replicas = [sender_replica]
        comparison = item["comparison"]
        if previous is None:
            if (
                origin["instance_key"] != sender
                or origin["global_id"] != sender_replica["global_id"]
                or origin.get("created_at") != sender_replica.get("native_created_at")
                or (
                    origin["object_type"] == "issue"
                    and origin["issue_index"] != sender_replica["issue_index"]
                )
            ):
                raise ManifestConflict("unrecognized metadata has no valid B origin")
            comparison = {**comparison, "original_baseline": None, "confirmed_import": None}
        else:
            original = previous["comparison"]
            target_replica = _replica(previous, recipient)
            if target_replica is None or target_replica["repository"] != scope:
                raise ManifestConflict(
                    "metadata capture has no forward replica in the A repository"
                )
            replicas.insert(0, target_replica)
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
            comparison = {
                **original,
                "confirmed_import": imported,
                "current": comparison["current"],
            }
        facts[identifier] = {**item, "comparison": comparison, "replicas": replicas}
        if identifier in include_origins or comparison["current"] != comparison["confirmed_import"]:
            selected_ids.add(identifier)
            if include_parent_facts and parent_id is not None:
                # The receiver needs the sender's issue index even when only
                # the child changed. The unchanged parent is evidence only.
                selected_ids.add(parent_id)
    if not selected_ids <= facts.keys():
        raise ManifestConflict("changed comment lacks its captured parent issue")
    return {
        **captured,
        "mode": "return",
        "forward_reference": {"manifest_id": manifest_id, "digest_sha256": forward.digest_sha256},
        "objects": [item for identifier, item in facts.items() if identifier in selected_ids],
    }
