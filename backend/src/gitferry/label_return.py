"""Return repository label definitions using admitted forward and confirmed import facts."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from gitferry.application_package import PackageArtifact, PackageError
from gitferry.metadata_operations import label_values
from gitferry.state_codec import canonical_json, now, origin_id
from gitferry.state_store import StateStore
from gitferry.transport_state import _insert_origin, _insert_replica

LABEL_RULESET = "gitea-label-fields"


def label_origin_id(origin: Mapping[str, str]) -> str:
    return origin_id(origin["instance_key"], origin["repository"], "label", origin["global_id"])


def label_baseline_id(forward_id: str, identifier: str) -> str:
    return "return-label-" + hashlib.sha256(f"{forward_id}:{identifier}".encode()).hexdigest()


def forward_selects_labels(forward: PackageArtifact) -> bool:
    return bool(
        forward.document["schema_version"] == 4 and forward.document["inventory"]["include_labels"]
    )


def _forward_labels(forward: PackageArtifact) -> dict[str, dict[str, Any]]:
    return {
        label_origin_id(item["origin"]): item
        for item in forward.document.get("content", [])
        if item["kind"] == "label"
    }


def confirmed_forward_operation(
    state: StateStore,
    forward: PackageArtifact,
    sender: str,
    scope: str,
    identifier: str,
    operation_type: str,
) -> sqlite3.Row:
    # Replayed plans can share an operation, but a different package's
    # confirmation cannot establish the import state for these bytes.
    with state.read_connection() as connection:
        rows: list[sqlite3.Row] = connection.execute(
            "SELECT DISTINCT operation.operation_id, operation.target_global_id, "
            "operation.target_issue_index, "
            "operation.intent_json, operation.intent_hash, event.from_status, event.reason, "
            "event.evidence_json FROM transfer_plans AS plan "
            "JOIN plan_steps AS step USING (plan_id) "
            "JOIN operations AS operation USING (operation_id) "
            "JOIN operation_events AS event USING (operation_id) "
            "WHERE plan.target_instance_key=? AND plan.status='confirmed' "
            "AND json_extract(plan.document_json, '$.inventory.request.mode')='first-import' "
            "AND json_extract(plan.document_json, '$.inventory.request.package_digest')=? "
            "AND operation.target_instance_key=? AND operation.target_repository_scope=? "
            "AND operation.origin_id=? AND operation.operation_type=? "
            "AND operation.status='confirmed' AND event.to_status='confirmed'",
            (sender, forward.digest_sha256, sender, scope, identifier, operation_type),
        ).fetchall()
    if len(rows) != 1 or rows[0]["evidence_json"] is None:
        raise PackageError("metadata return has no verified forward import observation")
    return rows[0]


def _confirmed_label_values(
    state: StateStore, forward: PackageArtifact, sender: str, scope: str, identifier: str
) -> tuple[str, dict[str, str]]:
    row = confirmed_forward_operation(state, forward, sender, scope, identifier, "create_label")
    return str(row["target_global_id"]), label_values(verified_definition_observation(row))


def verified_definition_observation(row: sqlite3.Row) -> dict[str, Any]:
    event = json.loads(row["evidence_json"])
    evidence = event.get("observed_state")
    if (
        evidence is None
        and row["from_status"] == "outcome_unknown"
        and row["reason"] == "explicit reconciliation"
        and event.get("intent_hash") == row["intent_hash"]
        and event.get("target_global_id") == row["target_global_id"]
    ):
        # Earlier reconciliation checked every selected field against the durable
        # intent and recorded its hash, without a separate snapshot.
        intent = json.loads(row["intent_json"])
        evidence = intent.get("values", intent)
    if not isinstance(evidence, dict):
        raise PackageError("confirmed metadata import has no recorded selected fields")
    return evidence


def build_label_return(
    state: StateStore, forward: PackageArtifact, captured: dict[str, Any]
) -> list[dict[str, Any]]:
    """Compare B label fields with the actual confirmed B import, retaining the A facts."""
    if not forward_selects_labels(forward):
        return []
    sender = captured["sender"]["instance_key"]
    original = _forward_labels(forward)
    changed_labels = []
    for item in captured["content"]:
        if item["kind"] != "label":
            continue
        origin = item["origin"]
        identifier = label_origin_id(origin)
        current = label_values(item["values"])
        previous = original.get(identifier)
        original_values = None
        imported_values = None
        if previous is None:
            if origin["instance_key"] != sender or origin["global_id"] != item["source_native_id"]:
                raise PackageError("new label does not have a B-native origin")
        else:
            original_values = label_values(previous["values"])
            native_id, imported_values = _confirmed_label_values(
                state, forward, sender, item["repository"], identifier
            )
            mapping = state.get_object_mapping(identifier, sender)
            if (
                mapping.target_repository_scope != item["repository"]
                or mapping.target_global_id != item["source_native_id"]
                or native_id != mapping.target_global_id
            ):
                raise PackageError("captured label differs from the verified B replica")
            if current == imported_values:
                continue
        changed_labels.append(
            {
                "origin": origin,
                "source_native_id": item["source_native_id"],
                "comparison": {
                    "ruleset": LABEL_RULESET,
                    "ruleset_version": 1,
                    "original_baseline": original_values,
                    "confirmed_import": imported_values,
                    "current": current,
                },
            }
        )
    return changed_labels


def admit_return_labels(
    connection: sqlite3.Connection, artifact: PackageArtifact, forward: PackageArtifact
) -> list[str]:
    """Record B-side claims and original A comparison facts without changing A mappings."""
    labels = artifact.document.get("return_labels", [])
    if not labels:
        return []
    if not forward_selects_labels(forward):
        raise PackageError("return label was absent from the forward class selection")
    sender = artifact.document["sender"]["instance_key"]
    target = artifact.document["recipient"]["instance_key"]
    prior = _forward_labels(forward)
    forward_id = forward.document["package_id"]
    identifier_list = []
    for label in labels:
        origin = label["origin"]
        identifier = label_origin_id(origin)
        original = label["comparison"]["original_baseline"]
        imported = label["comparison"]["confirmed_import"]
        if identifier in prior:
            local_value = prior[identifier]
            mapping = connection.execute(
                "SELECT target_repository_scope,target_global_id FROM object_mappings "
                "WHERE origin_id=? AND target_instance_key=?",
                (identifier, target),
            ).fetchone()
            if (
                original != label_values(local_value["values"])
                or imported is None
                or mapping is None
                or tuple(mapping) != (origin["repository"], local_value["source_native_id"])
            ):
                raise PackageError("return label disagrees with the immutable A label baseline")
            baseline_id = label_baseline_id(forward_id, identifier)
            encoded = canonical_json(original)
            timestamp = now()
            connection.execute(
                "INSERT INTO baselines VALUES (?,?,?,?,?,?,?,?,1,NULL,NULL,?,?) "
                "ON CONFLICT(baseline_id) DO NOTHING",
                (
                    baseline_id,
                    forward_id,
                    identifier,
                    LABEL_RULESET,
                    1,
                    encoded,
                    encoded,
                    encoded,
                    timestamp,
                    timestamp,
                ),
            )
        elif (
            original is not None
            or imported is not None
            or origin["instance_key"] != sender
            or origin["global_id"] != label["source_native_id"]
        ):
            raise PackageError("return label does not establish a B-native origin")
        identifier_list.append(record_label_sender_replica(connection, label, sender))
    return identifier_list


def record_label_sender_replica(
    connection: sqlite3.Connection, label: dict[str, Any], sender: str
) -> str:
    origin = label["origin"]
    identifier = _insert_origin(connection, {"origin": origin})
    _insert_replica(
        connection,
        identifier,
        "label",
        {
            "instance_key": sender,
            "repository": origin["repository"],
            "global_id": label["source_native_id"],
        },
    )
    return identifier


def select_label_returns(
    state: StateStore, document: dict[str, Any], target: str
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[str]]:
    """Build existing plan inputs from locally admitted, immutable comparison facts."""
    content = []
    conflicts = []
    for label in document.get("return_labels", []):
        origin = label["origin"]
        identifier = label_origin_id(origin)
        comparison = label["comparison"]
        original = comparison["original_baseline"]
        imported = comparison["confirmed_import"]
        current = comparison["current"]
        baseline_id = None
        if original is not None:
            baseline_id = label_baseline_id(document["forward_reference"]["package_id"], identifier)
            try:
                baseline = state.get_baseline(baseline_id)
            except KeyError:
                conflicts.append(
                    {
                        "ref": identifier,
                        "code": "baseline-unavailable",
                        "reason": "original label baseline requires local admission",
                    }
                )
                continue
            if baseline.baseline != original:
                conflicts.append(
                    {
                        "ref": identifier,
                        "code": "baseline-mismatch",
                        "reason": "original label baseline differs from local evidence",
                    }
                )
                continue
            current = {
                key: value if value != imported[key] else original[key]
                for key, value in current.items()
            }
            if current == original:
                continue
        content.append(
            {
                "kind": "label",
                "origin_id": identifier,
                "repository": origin["repository"],
                "baseline_id": baseline_id,
                "values": current,
            }
        )
    blocked = []
    if content:
        content_origins = {item["origin_id"] for item in content}
        with state.read_connection() as connection:
            blocked = [
                str(row["operation_id"])
                for row in connection.execute(
                    "SELECT operation_id,origin_id FROM operations "
                    "WHERE target_instance_key=? "
                    "AND operation_type IN ('create_label','update_label') "
                    "AND status IN ('outcome_unknown','executing','conflict','failed')",
                    (target,),
                )
                if row["origin_id"] in content_origins
            ]
    return content, conflicts, blocked
