from pathlib import Path
from typing import Any

import pytest
from gitferry.application_package import PackageArtifact, PackageError
from gitferry.gitea_metadata import MetadataTargetConflict
from gitferry.metadata_operations import prepare_metadata_operation, verify_release_target
from gitferry.operations import OperationExecutor
from gitferry.release_return import build_release_returns
from gitferry.state_store import OriginKey, TargetConfirmation
from gitferry.transfer_plans import PlanService
from test_transfer_plans import _store

SCOPE = "owner/repo"
CREATED = "2026-12-01T10:00:00Z"
OBSERVED = "2026-12-02T10:00:00Z"
ORIGIN = {"instance_key": "source", "repository": SCOPE, "object_type": "release", "global_id": "7"}
AUTHOR = {"realm_key": "source-realm", "login": "author-a", "external_id": "11", "ou_path": "/"}
VALUES = {
    "tag_name": "v1",
    "target_commitish": "main",
    "name": "Version one",
    "body": "Original",
    "draft": False,
    "prerelease": False,
}


def test_release_return_pins_b_import_and_preserves_a_timestamp(tmp_path: Path) -> None:
    state, authority = _store(tmp_path)
    state.register_instance("source", "A", "https://source.example", "install-a")
    state.register_realm("source-realm", "Source identities", "source-realm-marker")
    state.confirm_identity_binding(
        binding_id="release-author",
        source_realm_key="source-realm",
        source_login="author-a",
        source_external_id="11",
        source_ou_path="/",
        target_instance_key="target",
        target_account_id=21,
        target_login="author-b",
        mapping_version=1,
    )
    origin = state.register_origin(OriginKey("source", SCOPE, "release", "7"))
    forward = PackageArtifact(
        tmp_path,
        "a" * 64,
        {
            "schema_version": 4,
            "inventory": {"include_releases": True},
            "content": [
                {
                    "kind": "release",
                    "origin": ORIGIN,
                    "source_created_at": CREATED,
                    "values": VALUES,
                }
            ],
        },
        {},
    )
    operation = prepare_metadata_operation(
        state,
        origin_id=origin.id,
        target_instance_key="target",
        target_repository_scope=SCOPE,
        operation_type="create_release",
        values=VALUES,
        author=AUTHOR,
    )
    plans = PlanService(state)
    plan = plans.create(
        target_instance_key="target",
        profile_revision=1,
        evidence_digest=authority,
        round_key="first",
        inventory={"request": {"mode": "first-import", "package_digest": forward.digest_sha256}},
        operation_ids=[operation.operation_id],
        dependencies={operation.operation_id: []},
    )
    plans.queue(plan["plan_id"], plan["digest"])
    plans.begin(plan["plan_id"])
    plans.finish(plan["plan_id"], "running")
    with OperationExecutor(state, "release-import") as executor:
        executor.execute(
            operation.operation_id,
            lambda _: TargetConfirmation("17", None, OBSERVED, VALUES),
        )
    plans.finish(plan["plan_id"], "confirmed")
    facts = {
        "kind": "release",
        "repository": SCOPE,
        "origin": ORIGIN,
        "source_native_id": "17",
        "source_created_at": OBSERVED,
        "values": VALUES.copy(),
        "author": {"realm_key": "b", "login": "author-b", "external_id": "21", "ou_path": "/"},
    }
    captured: dict[str, Any] = {"sender": {"instance_key": "target"}, "content": [facts]}
    assert build_release_returns(state, forward, captured) == []
    facts["values"]["body"] = "New release text"
    (returned,) = build_release_returns(state, forward, captured)
    assert returned["origin_created_at"] == CREATED
    assert returned["source_created_at"] == OBSERVED
    assert returned["comparison"]["original_baseline"] == VALUES
    assert returned["comparison"]["confirmed_import"] == VALUES
    assert returned["comparison"]["current"]["body"] == "New release text"
    facts["author"]["external_id"] = "99"
    with pytest.raises(PackageError, match="verified B actor"):
        build_release_returns(state, forward, captured)


def test_pinned_release_tag_ignores_advanced_branch_and_detects_tag_drift():
    class Forge:
        def resolve_git_target(self, repository: str, commitish: str) -> str:
            return "b" * 40

        def tag_target(self, repository: str, tag: str) -> str:
            return "a" * 40

    forge = Forge()
    verify_release_target(forge, SCOPE, VALUES, tag_oid="a" * 40)  # type: ignore[arg-type]
    with pytest.raises(MetadataTargetConflict, match="another target"):
        verify_release_target(forge, SCOPE, VALUES, tag_oid="b" * 40)  # type: ignore[arg-type]
