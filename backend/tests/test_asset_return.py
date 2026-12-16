import hashlib
from pathlib import Path
from typing import Any

import pytest
from gitferry.application_package import PackageArtifact, PackageError, inspect_package
from gitferry.asset_return import admit_asset_returns, build_asset_returns, select_asset_returns
from gitferry.state_store import OriginKey, StateStore
from test_application_package_v6 import return_manifest, return_package, write_v6

DATA = b"synthetic release and issue payload\x00\xff"
REPOSITORY = "synthetic/selected"


def test_new_b_asset_keeps_a_parent_origin_and_verified_payload(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "asset.sqlite")
    a, b = "gitea-a-example", "gitea-b-example"
    state.register_instance(a, "System A", "https://a.example", "install-a")
    state.register_instance(b, "System B", "https://b.example", "install-b")
    issue = state.register_origin(OriginKey(a, REPOSITORY, "issue", "11", 3))
    original = {
        "kind": "attachment",
        "origin": {
            "instance_key": b,
            "repository": REPOSITORY,
            "object_type": "attachment",
            "global_id": "71",
        },
        "parent_origin": {
            "instance_key": a,
            "repository": REPOSITORY,
            "object_type": "issue",
            "global_id": "11",
        },
        "repository": REPOSITORY,
        "source_native_id": "71",
        "source_created_at": "2026-11-20T10:31:00Z",
        "name": "new-attachment.bin",
        "media_type": "application/octet-stream",
        "file": {"size": len(DATA), "path": "assets/71", "sha256": "0" * 64},
    }
    snapshot = {
        "repositories": [
            {
                "repository": REPOSITORY,
                "issues": [
                    {
                        "attachments": [
                            {
                                "global_id": "71",
                                "uuid": "synthetic-id",
                                "size": len(DATA),
                                "download_url": "https://b.example/attachments/synthetic-id",
                            }
                        ],
                        "comments": [],
                    }
                ],
                "releases": [],
            }
        ]
    }
    forward = PackageArtifact(
        tmp_path,
        "e" * 64,
        {
            "schema_version": 4,
            "inventory": {"include_attachments": True, "include_release_assets": False},
            "content": [],
        },
        {},
    )

    class Client:
        def download_asset(self, asset: dict[str, Any], destination: Path, *, max_bytes: int):
            assert asset["uuid"] == "synthetic-id"
            assert len(DATA) <= max_bytes
            destination.write_bytes(DATA)
            return len(DATA), hashlib.sha256(DATA).hexdigest(), "application/octet-stream"

    directory = tmp_path / "return"
    directory.mkdir()
    captured = {"sender": {"instance_key": b}, "content": [original]}
    returned = build_asset_returns(
        state,
        forward,
        captured,
        snapshot,
        Client(),
        directory,
        4096,  # type: ignore[arg-type]
    )
    package = return_package()
    package["return_assets"] = returned
    write_v6(directory, manifest=return_manifest(), package=package)
    artifact = inspect_package(directory)
    with state.transaction() as connection:
        (identifier,) = admit_asset_returns(connection, artifact, forward)
    assert state.get_origin(identifier).key.parent_origin_id == issue.id
    assert state.get_object_mapping(identifier, b).target_global_id == "71"
    with pytest.raises(KeyError):
        state.get_object_mapping(identifier, a)
    (row,) = select_asset_returns(artifact.document)
    assert row["values"]["parent_origin_id"] == issue.id
    assert row["values"]["sha256"] == hashlib.sha256(DATA).hexdigest()
    member = directory / row["values"]["member"]
    member.write_bytes(b"X" * len(DATA))
    with pytest.raises(PackageError, match="asset payload size or digest"):
        inspect_package(directory)
