from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from gitferry.application_package import PackageError, inspect_package, write_package
from gitferry.transport import write_transport

ROOT = Path(__file__).resolve().parents[2]


def return_package() -> dict[str, Any]:
    value = json.loads((ROOT / "examples/application-package-return.v5.json").read_bytes())
    value["schema_version"] = 6
    value["realms"] = [
        {
            "realm_key": "synthetic-directory-b",
            "kind": "external",
            "description": "Synthetic B realm; claim only, no local authorization",
        }
    ]
    value["metadata"] = {
        "directory": "metadata",
        "manifest_id": "comments-return-1",
        "digest_sha256": "0" * 64,
        "issue_authors": [],
    }
    return value


def return_manifest() -> dict[str, Any]:
    return json.loads((ROOT / "examples/transport-return.v2.json").read_bytes())


def author_relation(origin: dict[str, Any]) -> dict[str, Any]:
    return {
        "origin": {
            key: origin[key] for key in ("instance_key", "repository", "object_type", "global_id")
        },
        "author": {
            "realm_key": "synthetic-directory-b",
            "login": "issue-author-b",
            "external_id": "SYNTHETIC-B-ISSUE-AUTHOR-1",
            "ou_path": "OU=People,DC=b,DC=invalid",
        },
    }


def write_v6(
    directory: Path,
    *,
    manifest: dict[str, Any] | None = None,
    package: dict[str, Any] | None = None,
    normalize_endpoints: bool = True,
) -> None:
    outer = package or return_package()
    embedded = manifest or return_manifest()
    if normalize_endpoints:
        outer["sender"] = {
            key: embedded["sender"][key] for key in ("instance_key", "installation_marker")
        }
        outer["recipient"] = {
            key: embedded["recipient"][key] for key in ("instance_key", "installation_marker")
        }
        outer["repositories"][0]["origin"]["instance_key"] = outer["recipient"]["instance_key"]
    embedded["transfer_round_id"] = outer["transfer_round_id"]
    if not outer["metadata"]["issue_authors"]:
        outer["metadata"]["issue_authors"] = [
            author_relation(item["origin"])
            for item in embedded["objects"]
            if item["origin"]["object_type"] == "issue"
        ]
    transport = write_transport(directory / "metadata", embedded)
    outer["metadata"]["manifest_id"] = embedded["manifest_id"]
    if outer["metadata"]["digest_sha256"] == "0" * 64:
        outer["metadata"]["digest_sha256"] = transport.digest_sha256
    write_package(directory, outer)


def test_v6_joint_return_carrier_validates_and_reloads_metadata(tmp_path: Path) -> None:
    write_v6(tmp_path)

    artifact = inspect_package(tmp_path)

    assert artifact.document["schema_version"] == 6
    assert artifact.document["realms"][0]["realm_key"] == "synthetic-directory-b"
    assert artifact.document["metadata"]["issue_authors"][0]["author"]["login"] == (
        "issue-author-b"
    )
    assert artifact.files["metadata/manifest.json"][0] > 0


@pytest.mark.parametrize(
    "target, change, message",
    [
        (
            "package",
            lambda package: package["metadata"].update({"digest_sha256": "f" * 64}),
            "identity or direction",
        ),
        (
            "manifest",
            lambda manifest: manifest["selected_repositories"].append(
                {
                    "repository": "synthetic/outside",
                    "object_types": ["issue"],
                    "fields": ["title"],
                    "capabilities": ["issue-create"],
                    "limitations": ["synthetic-only"],
                }
            ),
            "outside the package",
        ),
    ],
)
def test_v6_rejects_forged_direction_digest_or_scope(
    tmp_path: Path, target: str, change: Any, message: str
) -> None:
    embedded = return_manifest()
    outer = return_package()
    if target == "manifest":
        change(embedded)
    else:
        change(outer)
    with pytest.raises(PackageError, match=message):
        write_v6(tmp_path, manifest=embedded, package=outer)


def test_v6_rejects_unscoped_object_origin(tmp_path: Path) -> None:
    embedded = return_manifest()
    embedded["objects"][0]["origin"]["repository"] = "synthetic/outside"

    with pytest.raises(PackageError, match="origin is outside"):
        write_v6(tmp_path, manifest=embedded)


def test_v6_rejects_embedded_return_from_wrong_sender(tmp_path: Path) -> None:
    embedded = return_manifest()
    embedded["sender"]["instance_key"] = "unexpected-sender"

    with pytest.raises(PackageError, match="identity or direction"):
        write_v6(tmp_path, manifest=embedded, normalize_endpoints=False)


@pytest.mark.parametrize("missing", [False, True])
def test_v6_requires_matching_sender_parent_facts(tmp_path: Path, missing: bool) -> None:
    embedded = return_manifest()
    comment = next(
        item for item in embedded["objects"] if item["origin"]["object_type"] == "issue_comment"
    )
    if missing:
        embedded["objects"] = [comment]
    else:
        comment["replicas"][0]["parent_issue_index"] = "900"

    with pytest.raises(PackageError, match="comment parent issue facts|disagrees with its parent"):
        write_v6(tmp_path, manifest=embedded)


def test_v6_rejects_embedded_transport_v1(tmp_path: Path) -> None:
    embedded = json.loads((ROOT / "examples/transport-return.v1.json").read_bytes())

    with pytest.raises(PackageError, match="metadata transfer identity or direction"):
        write_v6(tmp_path, manifest=embedded)


def test_v6_rejects_third_instance_replica(tmp_path: Path) -> None:
    embedded = return_manifest()
    comment = next(
        item for item in embedded["objects"] if item["origin"]["object_type"] == "issue_comment"
    )
    third_replica = copy.deepcopy(comment["replicas"][0])
    third_replica["instance_key"] = "third-instance"
    third_replica["global_id"] = "999"
    comment["replicas"].append(third_replica)

    with pytest.raises(PackageError, match="outside the selected A/B transfer"):
        write_v6(tmp_path, manifest=embedded)


def test_v6_rejects_issue_author_relations_that_do_not_cover_issues(tmp_path: Path) -> None:
    embedded = return_manifest()
    outer = return_package()
    # The helper derives exact author rows; add a duplicate to prove duplicates are rejected.
    issue = next(
        item["origin"] for item in embedded["objects"] if item["origin"]["object_type"] == "issue"
    )
    relation = author_relation(issue)
    outer["metadata"]["issue_authors"] = [copy.deepcopy(relation), copy.deepcopy(relation)]

    with pytest.raises(PackageError, match="duplicate issue author"):
        write_v6(tmp_path, manifest=embedded, package=outer)


def test_v6_rejects_embedded_payloads_until_supported(tmp_path: Path) -> None:
    embedded = return_manifest()
    embedded["payloads"] = [
        {
            "path": "issue/1.json",
            "sha256": hashlib.sha256(b"x").hexdigest(),
            "size": 1,
            "purpose": "issue-payload",
        }
    ]
    payload = tmp_path / "metadata/issue/1.json"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x")

    with pytest.raises(PackageError, match="payloads are not supported"):
        write_v6(tmp_path, manifest=embedded)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("valid", None),
        ("cross-repository", "crosses repository"),
        ("missing-issue", "missing its selected issue"),
        ("invented-baseline", "changes its issue's forward identity"),
    ],
)
def test_v6_label_assignment_uses_selected_scoped_origins(
    tmp_path: Path, change: str, error: str | None
) -> None:
    embedded = return_manifest()
    issue = next(
        item["origin"] for item in embedded["objects"] if item["origin"]["object_type"] == "issue"
    )
    origin = {key: issue[key] for key in ("instance_key", "repository", "object_type", "global_id")}
    label = {**origin, "object_type": "label", "global_id": "71"}
    comparison = {
        "ruleset": "gitea-issue-label-origins",
        "ruleset_version": 1,
        "original_baseline": None,
        "confirmed_import": None,
        "current": [label],
    }
    package = return_package()
    package["return_label_assignments"] = [{"issue_origin": origin, "comparison": comparison}]
    if change == "cross-repository":
        label["repository"] = "other/repo"
    elif change == "missing-issue":
        origin["global_id"] = "999"
    elif change == "invented-baseline":
        comparison["original_baseline"] = []
        comparison["confirmed_import"] = []
    if error is not None:
        with pytest.raises(PackageError, match=error):
            write_v6(tmp_path, manifest=embedded, package=package)
    else:
        write_v6(tmp_path, manifest=embedded, package=package)
        assert (
            inspect_package(tmp_path).document["return_label_assignments"]
            == (package["return_label_assignments"])
        )


@pytest.mark.parametrize("case", ["valid", "unknown-realm", "duplicate-tag"])
def test_v6_release_carries_explicit_author_realm_and_unique_tag(tmp_path: Path, case: str) -> None:
    manifest = return_manifest()
    package = return_package()
    package["return_releases"] = [
        {
            "origin": {
                "instance_key": manifest["sender"]["instance_key"],
                "repository": manifest["selected_repositories"][0]["repository"],
                "object_type": "release",
                "global_id": "71",
            },
            "source_native_id": "71",
            "source_created_at": "2026-11-20T10:31:00Z",
            "origin_created_at": "2026-11-20T10:31:00Z",
            "author": {
                "realm_key": "unknown" if case == "unknown-realm" else "synthetic-directory-b",
                "login": "author-b",
                "external_id": "81",
                "ou_path": "/",
            },
            "comparison": {
                "ruleset": "gitea-release-fields",
                "ruleset_version": 1,
                "original_baseline": None,
                "confirmed_import": None,
                "current": {
                    "tag_name": "v1",
                    "target_commitish": "main",
                    "name": "Version one",
                    "body": "Release notes",
                    "draft": False,
                    "prerelease": False,
                },
            },
        }
    ]
    if case == "unknown-realm":
        with pytest.raises(PackageError, match="author references an undeclared realm"):
            write_v6(tmp_path, manifest=manifest, package=package)
    elif case == "duplicate-tag":
        previous = package["return_releases"][0]
        package["return_releases"].append(
            {
                **previous,
                "source_native_id": "72",
                "origin": {**previous["origin"], "global_id": "72"},
            }
        )
        with pytest.raises(PackageError, match="same repository tag or name"):
            write_v6(tmp_path, manifest=manifest, package=package)
    else:
        write_v6(tmp_path, manifest=manifest, package=package)
        assert inspect_package(tmp_path).document["return_releases"] == package["return_releases"]
