from __future__ import annotations

import hashlib
from pathlib import Path

from gitferry.application_package import inspect_package, load_package_metadata, write_package
from gitferry.package_selection import build_package_selection
from gitferry.state_codec import origin_id
from gitferry.state_store import OriginKey, StateStore
from test_application_package import selection
from test_application_package_v6 import return_manifest, return_package, write_v6
from test_plan_application import configured_plan


def test_structure_scopes_and_members_do_not_consume_author_credentials(tmp_path: Path) -> None:
    state, _ = configured_plan(tmp_path)
    document = {
        "format": "gitferry.application-package",
        "schema_version": 1,
        "package_id": "selection-structure",
        "transfer_round_id": "round-structure",
        "producer_version": "test",
        "created_at": "2026-11-21T12:00:00Z",
        "mode": "first-import",
        "sender": {"instance_key": "source", "installation_marker": "install-source"},
        "recipient": {"instance_key": "target", "installation_marker": "install-target"},
        "repositories": [
            {
                "origin": {"instance_key": "source", "global_id": "51"},
                "repository": "org/repo",
                "organization": {
                    "origin": {"instance_key": "source", "global_id": "50"},
                    "name": "org",
                },
                "teams": [
                    {
                        "origin": {"instance_key": "source", "global_id": "52"},
                        "name": "writers",
                        "permission": "write",
                        "members": [
                            {
                                "realm_key": "source-realm",
                                "login": "issue-author",
                                "external_id": "external-2",
                                "ou_path": "OU=Source",
                            }
                        ],
                    }
                ],
                "bundle": None,
            }
        ],
        "realms": [{"realm_key": "source-realm", "kind": "external", "description": "synthetic"}],
        "metadata": None,
        "inventory_complete": False,
        "limitations": ["synthetic"],
        "deletion_semantics": "absence-does-not-delete",
    }
    package_dir = tmp_path / "package"
    package_dir.mkdir()
    package = write_package(package_dir, document)
    result = build_package_selection(
        state,
        package,
        "package",
        include_metadata=False,
        apply_members=True,
        author_credential_refs={},
    )
    request = result["request"]
    assert request["repositories"][0]["organization_origin_id"] == origin_id(
        "source", "org", "organization", "50"
    )
    assert request["repositories"][0]["teams"][0]["origin_id"] == origin_id(
        "source", "org", "team", "52"
    )
    assert request["repositories"][0]["teams"][0]["members"] == [
        {"binding_id": "issue-author", "role": "write"}
    ]
    assert result["missing_credentials"] == []


def test_selection_is_read_only_and_reports_unknown_operations(tmp_path: Path) -> None:
    state, _ = configured_plan(tmp_path)
    document = selection()
    package_dir = tmp_path / "package"
    package_dir.mkdir()
    package = write_package(package_dir, document)
    repo_origin = origin_id("source", "synthetic/selected", "repository", "9007199254740993")
    state.register_origin(
        OriginKey("source", "synthetic/selected", "repository", "9007199254740993")
    )
    operation = state.prepare_operation(
        operation_id="unknown-selection-operation",
        origin_id=repo_origin,
        target_instance_key="target",
        target_repository_scope="synthetic/selected",
        operation_type="create_repository",
        mapping_version=1,
        baseline_id=None,
        intent={"name": "selected"},
    )
    with state.transaction() as connection:
        connection.execute(
            "UPDATE operations SET status='outcome_unknown', error_reason='synthetic' "
            "WHERE operation_id=?",
            (operation.operation_id,),
        )
    before = state.path.read_bytes()
    result = build_package_selection(
        state,
        package,
        "package",
        include_metadata=False,
        apply_members=False,
        author_credential_refs={},
    )
    assert result["blocked_operations"] == ["unknown-selection-operation"]
    assert state.path.read_bytes() == before


def test_return_selection_defers_existing_branch_ancestry_to_bundle_preflight(
    tmp_path: Path,
) -> None:
    state = StateStore(tmp_path / "state.sqlite")
    state.register_instance("a", "A", "https://a.invalid", "install-a")
    state.register_instance("b", "B", "https://b.invalid", "install-b")
    origin = state.register_origin(OriginKey("a", "org/repo", "repository", "41"))
    state.add_object_mapping(origin.id, "a", "org/repo", "41")
    payload = b"synthetic return bundle"
    document = {
        "format": "gitferry.application-package",
        "schema_version": 5,
        "package_id": "return-existing-branch",
        "transfer_round_id": "round-existing-branch",
        "producer_version": "test",
        "created_at": "2026-11-27T08:00:00Z",
        "mode": "return",
        "sender": {"instance_key": "b", "installation_marker": "install-b"},
        "recipient": {"instance_key": "a", "installation_marker": "install-a"},
        "forward_reference": {"package_id": "forward", "digest_sha256": "a" * 64},
        "repositories": [
            {
                "origin": {"instance_key": "a", "global_id": "41"},
                "repository": "org/repo",
                "bundle": {
                    "path": "bundles/return.bundle",
                    "size": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                },
                "comparison": {
                    "ruleset": "git-refs",
                    "ruleset_version": 1,
                    "original_baseline": {"refs/heads/main": "1" * 40},
                    "confirmed_import": {"refs/heads/main": "1" * 40},
                    "desired": {"refs/heads/main": "2" * 40},
                },
            }
        ],
        "limitations": ["No deletion"],
        "deletion_semantics": "absence-does-not-delete",
    }
    package_dir = tmp_path / "package"
    (package_dir / "bundles").mkdir(parents=True)
    (package_dir / "bundles/return.bundle").write_bytes(payload)
    artifact = write_package(package_dir, document)

    accepted = build_package_selection(
        state,
        artifact,
        "package",
        include_metadata=False,
        apply_members=False,
        author_credential_refs={},
        return_baselines={"org/repo": {"refs/heads/main": "1" * 40}},
    )
    assert accepted["return_conflicts"] == []
    assert accepted["request"]["repositories"][0]["return_comparison"]["desired"] == {
        "refs/heads/main": "2" * 40
    }

    mismatched = build_package_selection(
        state,
        artifact,
        "package",
        include_metadata=False,
        apply_members=False,
        author_credential_refs={},
        return_baselines={"org/repo": {"refs/heads/main": "3" * 40}},
    )
    assert {item["code"] for item in mismatched["return_conflicts"]} == {"baseline-mismatch"}


def test_v6_return_selection_orders_b_born_issue_before_comment_and_requires_bindings(
    tmp_path: Path,
) -> None:
    state = StateStore(tmp_path / "state.sqlite")
    state.register_instance("gitea-a", "A", "https://a.invalid", "synthetic-a-install")
    state.register_instance("gitea-b", "B", "https://b.invalid", "synthetic-b-install")
    repository_origin = state.register_origin(
        OriginKey("gitea-a", "synthetic/selected", "repository", "9007199254740993")
    )
    state.add_object_mapping(
        repository_origin.id, "gitea-a", "synthetic/selected", "9007199254740993"
    )

    package = return_package()
    manifest = return_manifest()
    for item in manifest["objects"]:
        origin = item["origin"]
        origin["instance_key"] = "gitea-b"
        for replica in item["replicas"]:
            replica["instance_key"] = "gitea-b"
        parent = origin.get("parent_issue_origin")
        if parent is not None:
            parent["instance_key"] = "gitea-b"
    manifest["sender"] = {
        "instance_key": "gitea-b",
        "installation_marker": "synthetic-b-install",
    }
    manifest["recipient"].update(
        {"instance_key": "gitea-a", "installation_marker": "synthetic-a-install"}
    )
    package["metadata"]["issue_authors"] = []
    package_dir = tmp_path / "package"
    write_v6(package_dir, manifest=manifest, package=package)
    artifact = inspect_package(package_dir)

    state.register_realm("synthetic-directory-b", "Synthetic B realm", "external")
    selectors = [item["author"] for item in artifact.document["metadata"]["issue_authors"]] + [
        item["author"]
        for item in load_package_metadata(artifact).document["objects"]
        if "author" in item
    ]
    for index, selector in enumerate(selectors, 51):
        login = selector["login"]
        state.confirm_identity_binding(
            binding_id=login,
            source_realm_key=selector["realm_key"],
            source_login=login,
            source_external_id=selector["external_id"],
            source_ou_path=selector["ou_path"],
            target_instance_key="gitea-a",
            target_account_id=str(index),
            target_login=login,
            mapping_version=1,
        )

    selected = build_package_selection(
        state,
        artifact,
        "return-v6",
        include_metadata=True,
        apply_members=False,
        author_credential_refs={
            "issue-author-b": "issue-author-credential",
            "comment-author-b": "comment-author-credential",
        },
    )
    entries = selected["request"]["metadata"]
    assert [entry["origin_id"] for entry in entries] == [
        origin_id("gitea-b", "synthetic/selected", "issue", "41"),
        origin_id("gitea-b", "synthetic/selected", "comment", "42"),
    ], selected
    assert all(entry["baseline_id"] is None for entry in entries)
    assert selected["request"]["version"] == 2
    assert selected["request"]["content"] == []
    assert selected["missing_bindings"] == selected["missing_credentials"] == []
    assert selected["waiting_parents"] == []
    assert selected["no_changes"] is False

    labeled_manifest = return_manifest()
    labeled_package = return_package()
    labeled_package["package_id"] = "return-v6-labeled"
    for item in labeled_manifest["objects"]:
        item["origin"]["instance_key"] = labeled_package["sender"]["instance_key"]
        for replica in item["replicas"]:
            replica["instance_key"] = labeled_package["sender"]["instance_key"]
        if "parent_issue_origin" in item["origin"]:
            item["origin"]["parent_issue_origin"]["instance_key"] = labeled_package["sender"][
                "instance_key"
            ]
        if item["origin"]["object_type"] == "issue":
            item["comparison"]["current"]["labels"] = ["same-name-is-not-an-identity"]
    labeled_manifest["sender"] = {
        "instance_key": "gitea-b",
        "installation_marker": "synthetic-b-install",
    }
    labeled_manifest["recipient"].update(
        {"instance_key": "gitea-a", "installation_marker": "synthetic-a-install"}
    )
    labeled_package["metadata"]["issue_authors"] = []
    labeled_dir = tmp_path / "labeled-package"
    write_v6(labeled_dir, manifest=labeled_manifest, package=labeled_package)
    labeled = build_package_selection(
        state,
        inspect_package(labeled_dir),
        "return-v6-labeled",
        include_metadata=True,
        apply_members=False,
        author_credential_refs={
            "issue-author-b": "issue-author-credential",
            "comment-author-b": "comment-author-credential",
        },
    )
    assert labeled["request"]["metadata"] == []
    assert any("B-born issue labels" in item["reason"] for item in labeled["return_conflicts"])
    assert len(labeled["waiting_parents"]) == 1
