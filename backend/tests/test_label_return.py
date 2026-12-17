from pathlib import Path

import pytest
from gitferry.application_package import PackageArtifact, PackageError
from gitferry.label_assignment_return import admit_assignment_returns
from gitferry.label_return import (
    admit_return_labels,
    build_label_return,
    label_baseline_id,
    select_label_returns,
)
from gitferry.metadata_operations import prepare_metadata_operation
from gitferry.operations import OperationExecutor
from gitferry.state_store import OriginKey, StateStore, TargetConfirmation
from gitferry.transfer_plans import PlanService
from test_transfer_plans import _store

SCOPE = "owner/repo"
ORIGIN = {"instance_key": "source", "repository": SCOPE, "object_type": "label", "global_id": "1"}
ORIGINAL = {"name": "qualified", "color": "aabbcc", "description": "Original"}
IMPORTED = {**ORIGINAL, "description": "Confirmed import"}
CHANGED = {**IMPORTED, "color": "332211"}


def test_assignment_removal_is_refused_before_baseline_admission(tmp_path: Path) -> None:
    state, _ = _store(tmp_path)
    issue = {**ORIGIN, "object_type": "issue", "global_id": "11"}
    forward = PackageArtifact(
        tmp_path,
        "a" * 64,
        {
            "schema_version": 4,
            "package_id": "forward",
            "inventory": {"include_labels": True},
            "label_assignments": [{"issue_origin": issue, "label_origins": [ORIGIN]}],
        },
        {},
    )
    replacement = {**ORIGIN, "instance_key": "target"}
    returned = PackageArtifact(
        tmp_path,
        "b" * 64,
        {
            "recipient": {"instance_key": "target"},
            "return_label_assignments": [
                {
                    "issue_origin": issue,
                    "comparison": {
                        "original_baseline": [ORIGIN],
                        "confirmed_import": [ORIGIN],
                        "current": [replacement],
                    },
                },
            ],
        },
        {},
    )
    with state.transaction() as connection:
        with pytest.raises(PackageError, match="cannot remove existing issue label assignments"):
            admit_assignment_returns(connection, returned, forward)
        assert connection.execute("SELECT COUNT(*) FROM baselines").fetchone()[0] == 0


@pytest.mark.parametrize("legacy_reconciliation", [False, True])
def test_label_return_uses_only_the_confirmation_of_the_exact_forward_package(
    tmp_path: Path, legacy_reconciliation: bool
):
    state, authority = _store(tmp_path)
    state.register_instance("source", "A", "https://source.example", "source-install")
    origin = state.register_origin(OriginKey("source", SCOPE, "label", "1"))
    label = {
        "kind": "label",
        "repository": SCOPE,
        "origin": ORIGIN,
        "source_native_id": "1",
        "values": ORIGINAL,
    }
    forward = PackageArtifact(
        tmp_path,
        "a" * 64,
        {
            "schema_version": 4,
            "inventory": {"include_labels": True},
            "content": [label],
        },
        {},
    )
    current = {
        "sender": {"instance_key": "target"},
        "content": [{**label, "source_native_id": "81", "values": IMPORTED}],
    }
    operation = prepare_metadata_operation(
        state,
        origin_id=origin.id,
        target_instance_key="target",
        target_repository_scope=SCOPE,
        operation_type="create_label",
        values=IMPORTED,
    )
    service = PlanService(state)
    for digest in ("b" * 64, forward.digest_sha256):
        plan = service.create(
            target_instance_key="target",
            profile_revision=1,
            evidence_digest=authority,
            round_key="first",
            inventory={"request": {"mode": "first-import", "package_digest": digest}},
            operation_ids=[operation.operation_id],
            dependencies={operation.operation_id: []},
        )
        service.queue(plan["plan_id"], plan["digest"])
        service.begin(plan["plan_id"])
        service.finish(plan["plan_id"], "running")
        if legacy_reconciliation and digest != forward.digest_sha256:
            state.start_executor_session("interrupted import")
            state.claim_operation(operation.operation_id, "interrupted import")
            state.record_verified_create_response(
                operation.operation_id, TargetConfirmation("81", None)
            )
            state.start_executor_session("restarted import", recover_abandoned=True)
            state.resolve_unknown_operation(
                operation.operation_id,
                target_global_id="81",
                target_issue_index=None,
                observed_intent=operation.intent,
                evidence="Legacy label adapter verified the reviewed fields",
            )
            state.end_executor_session("restarted import")
        else:
            with OperationExecutor(state, "importing") as executor:
                executor.execute(
                    operation.operation_id,
                    lambda _: TargetConfirmation("81", None, observed_state=IMPORTED),
                )
        service.finish(plan["plan_id"], "confirmed")
        if digest != forward.digest_sha256:
            with pytest.raises(PackageError, match="verified forward import"):
                build_label_return(state, forward, current)

    assert build_label_return(state, forward, current) == []
    current["content"][0]["values"] = CHANGED
    comparison = build_label_return(state, forward, current)[0]["comparison"]
    assert comparison == {
        "ruleset": "gitea-label-fields",
        "ruleset_version": 1,
        "original_baseline": ORIGINAL,
        "confirmed_import": IMPORTED,
        "current": CHANGED,
    }


def test_label_admission_fixes_the_original_a_baseline_and_distinguishes_b_native_origin(
    tmp_path: Path,
):
    state = StateStore(tmp_path / "source.sqlite")
    state.register_instance("source", "A", "https://source.example", "source-install")
    state.register_instance("target", "B", "https://target.example", "target-install")
    origin = state.register_origin(OriginKey("source", SCOPE, "label", "1"))
    state.add_object_mapping(origin.id, "source", SCOPE, "1")
    state.create_transfer_round("forward", "source", "target", "selection")
    forward = PackageArtifact(
        tmp_path,
        "a" * 64,
        {
            "schema_version": 4,
            "package_id": "forward",
            "inventory": {"include_labels": True},
            "content": [
                {
                    "kind": "label",
                    "origin": ORIGIN,
                    "source_native_id": "1",
                    "values": ORIGINAL,
                }
            ],
        },
        {},
    )
    comparison = {
        "ruleset": "gitea-label-fields",
        "ruleset_version": 1,
        "original_baseline": ORIGINAL,
        "confirmed_import": IMPORTED,
        "current": CHANGED,
    }
    returned = {"origin": ORIGIN, "source_native_id": "81", "comparison": comparison}
    created_origin = {**ORIGIN, "instance_key": "target"}
    created = {
        "origin": created_origin,
        "source_native_id": "1",
        "comparison": {**comparison, "original_baseline": None, "confirmed_import": None},
    }
    artifact = PackageArtifact(
        tmp_path,
        "b" * 64,
        {
            "sender": {"instance_key": "target"},
            "recipient": {"instance_key": "source"},
            "return_labels": [returned, created],
        },
        {},
    )
    with state.transaction() as connection:
        identifiers = admit_return_labels(connection, artifact, forward)
    assert identifiers[0] == origin.id
    assert identifiers[0] != identifiers[1]
    assert state.get_object_mapping(origin.id, "source").target_global_id == "1"
    assert state.get_object_mapping(origin.id, "target").target_global_id == "81"
    with pytest.raises(KeyError):
        state.get_object_mapping(identifiers[1], "source")
    baseline_id = label_baseline_id("forward", origin.id)
    assert state.get_baseline(baseline_id).baseline == ORIGINAL
    request = {**artifact.document, "forward_reference": {"package_id": "forward"}}
    content, conflicts, blocked = select_label_returns(state, request, "source")
    assert not conflicts and not blocked
    assert content[0]["values"] == {**ORIGINAL, "color": CHANGED["color"]}
    assert content[0]["baseline_id"] == baseline_id
    assert content[1]["values"] == CHANGED
    assert content[1]["baseline_id"] is None
    comparison["original_baseline"] = {**ORIGINAL, "description": "Forged"}
    with pytest.raises(PackageError, match="immutable A label baseline"):
        with state.transaction() as connection:
            admit_return_labels(connection, artifact, forward)
    assert state.get_baseline(baseline_id).baseline == ORIGINAL
