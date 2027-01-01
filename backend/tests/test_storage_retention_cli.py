from __future__ import annotations

import json

import pytest
from gitferry.cli import main
from test_package_uploads import api, setup
from test_storage_retention import _make_stale_owned_part


def test_local_cli_requires_explicit_confirmation_and_removes_only_owned_part(
    tmp_path, monkeypatch, capsys
) -> None:
    service, _ = setup(tmp_path)
    _, part = _make_stale_owned_part(service, "cli-expired")
    monkeypatch.setenv("GITFERRY_WORK_DIR", str(service.paths.work_directory))
    monkeypatch.setenv("GITFERRY_PACKAGE_DIR", str(service.paths.package_directory))
    args = ["storage", "cleanup-expired-uploads", "--database", str(service.state.path)]

    with pytest.raises(SystemExit, match="2"):
        main(args)
    assert part.exists()
    assert main(args + ["--confirm"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == ["cli-expired"]
    assert not part.exists()


def test_cleanup_never_initializes_missing_database(tmp_path, capsys) -> None:
    database = tmp_path / "does-not-exist.sqlite3"
    assert (
        main(["storage", "cleanup-expired-uploads", "--database", str(database), "--confirm"]) == 2
    )
    assert json.loads(capsys.readouterr().out)["reason"] == "storage_unavailable"
    assert not database.exists()


def test_admin_storage_overview_has_limits_and_no_host_paths(tmp_path) -> None:
    client, service, _, _ = api(tmp_path)
    endpoint = "/api/v1/storage/retention/status"
    response = client.get(endpoint)
    assert response.status_code == 200
    data = response.json()
    assert data["maximum_upload_bytes"] == service.max_bytes
    assert data["archive_evidence_records"] == 0
    assert data["minimum_reserve_bytes"] >= 256 * 1024**2
    assert {role for volume in data["filesystems"] for role in volume["roles"]} == {
        "packages",
        "state",
        "work",
    }
    assert all(0 <= v["available_bytes"] <= v["capacity_bytes"] for v in data["filesystems"])
    assert str(tmp_path) not in response.text
    client.cookies.clear()
    assert client.get(endpoint).status_code == 401
