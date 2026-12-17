from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path
from typing import Any

import httpx
import pytest
from gitferry.cli import main
from gitferry.connection_profiles import ConnectionProfile, ProfileService
from gitferry.gitea_issues import GiteaIssueClient
from gitferry.issue_operations import (
    execute_issue_operation,
    preflight_issue_operation,
    prepare_issue_operation,
    resolve_unknown_issue_operation,
)
from gitferry.operations import OperationBlocked, OperationExecutor
from gitferry.state_store import MappingConflict, OperationConflict, OriginKey, StateStore

AUTHOR = {
    "realm_key": "realm-a",
    "login": "author-a",
    "external_id": "external-a",
    "ou_path": "OU=People",
}
VALUES = {
    "title": "Synthetic issue",
    "body": "Unicode ü\n**Markdown**",
    "state": "open",
    "labels": [],
}


class Issues:
    authenticated_login = "author-b"

    def __init__(self) -> None:
        self.objects: dict[int, dict[str, Any]] = {}
        self.posts = 0
        self.patches = 0
        self.lose_response = False
        self.lose_patch_response = False

    def get_issue(self, repository: str, issue_index: int) -> dict[str, Any]:
        assert repository == "org/repo"
        return deepcopy(self.objects[issue_index])

    def create_issue(self, repository: str, values: dict[str, Any]) -> dict[str, Any]:
        self.posts += 1
        value = {
            **deepcopy(values),
            "id": 101,
            "number": 7,
            "user": {"id": 52, "login": "author-b"},
            "created_at": "2026-01-01T00:00:00Z",
        }
        self.objects[7] = value
        if self.lose_response:
            raise RuntimeError("synthetic lost response")
        return deepcopy(value)

    def update_issue(
        self, repository: str, issue_index: int, values: dict[str, Any]
    ) -> dict[str, Any]:
        self.patches += 1
        self.objects[issue_index].update(deepcopy(values))
        if self.lose_patch_response:
            raise RuntimeError("synthetic lost PATCH response")
        return self.get_issue(repository, issue_index)


def configured(tmp_path: Path) -> tuple[StateStore, str]:
    state = StateStore(tmp_path / "state.sqlite3")
    state.register_instance("a", "A", "https://a.invalid", "install-a")
    state.register_instance("b", "B", "https://b.invalid", "install-b")
    state.register_realm("realm-a", "Realm A", "directory-a")
    state.confirm_identity_binding(
        binding_id="author",
        source_realm_key="realm-a",
        source_login="author-a",
        source_external_id="external-a",
        source_ou_path="OU=People",
        target_instance_key="b",
        target_account_id=52,
        target_login="author-b",
        mapping_version=1,
    )
    origin = state.register_origin(OriginKey("a", "org/repo", "issue", "11", 3))
    return state, origin.id


def prepare(state: StateStore, origin: str, **changes: Any) -> Any:
    args = dict(
        origin_id=origin,
        target_instance_key="b",
        target_repository_scope="org/repo",
        operation_type="create_issue",
        values=VALUES,
        author=AUTHOR,
    )
    return prepare_issue_operation(state, **{**args, **changes})


def test_native_author_same_id_update_and_stale_baseline_blocks(tmp_path: Path) -> None:
    state, origin = configured(tmp_path)
    client = Issues()
    created = prepare(state, origin)
    with OperationExecutor(state, "create") as executor:
        result = execute_issue_operation(state, executor, client, created.operation_id)
    assert result.target_global_id == "101" and result.target_issue_index == 7
    state.create_transfer_round("round", "a", "b", "org/repo")
    state.create_baseline(
        baseline_id="base",
        transfer_round_id="round",
        origin_id=origin,
        ruleset_name="gitea-issue-selected-fields",
        ruleset_version=1,
        baseline=VALUES,
        desired=VALUES,
        observed=VALUES,
        origin_created_at="2020-01-01T00:00:00Z",
        target_native_created_at="2026-01-01T00:00:00Z",
    )
    update = prepare(
        state,
        origin,
        operation_type="update_issue",
        baseline_id="base",
        values={**VALUES, "body": "Changed on B"},
    )
    with OperationExecutor(state, "update") as executor:
        changed = execute_issue_operation(state, executor, client, update.operation_id)
        assert (
            execute_issue_operation(state, executor, client, update.operation_id).status
            == "confirmed"
        )
    assert changed.target_global_id == result.target_global_id
    assert client.posts == 1 and client.patches == 1
    assert client.objects[7]["user"] == {"id": 52, "login": "author-b"}
    assert client.objects[7]["created_at"] == "2026-01-01T00:00:00Z"
    stale = prepare(
        state,
        origin,
        operation_type="update_issue",
        baseline_id="base",
        values={**VALUES, "body": "Stale change"},
    )
    with OperationExecutor(state, "stale") as executor, pytest.raises(OperationBlocked):
        execute_issue_operation(state, executor, client, stale.operation_id)
    assert client.patches == 1 and state.get_operation(stale.operation_id).status == "conflict"


def test_missing_author_and_changed_unknown_create_do_not_send(tmp_path: Path) -> None:
    state, origin = configured(tmp_path)
    with pytest.raises(OperationBlocked):
        prepare(state, origin, author={**AUTHOR, "realm_key": "other"})
    client = Issues()
    client.lose_response = True
    operation = prepare(state, origin)
    with OperationExecutor(state, "first") as executor, pytest.raises(OperationBlocked):
        execute_issue_operation(state, executor, client, operation.operation_id)
    assert state.get_operation(operation.operation_id).status == "outcome_unknown"
    with pytest.raises(OperationConflict):
        prepare(state, origin, values={**VALUES, "body": "new package content"})
    with OperationExecutor(state, "retry") as executor, pytest.raises(OperationBlocked):
        execute_issue_operation(state, executor, client, operation.operation_id)
    assert client.posts == 1


def test_separate_label_operation_owns_confirmed_issue_label_preflight(tmp_path: Path) -> None:
    state, origin = configured(tmp_path)
    client = Issues()
    operation = prepare(state, origin)
    with OperationExecutor(state, "create") as executor:
        execute_issue_operation(state, executor, client, operation.operation_id)

    client.objects[7]["labels"] = [{"name": "portable-priority"}]
    with pytest.raises(OperationBlocked, match="selected issue fields"):
        preflight_issue_operation(state, client, operation.operation_id)

    preflight_issue_operation(state, client, operation.operation_id, check_labels=False)


def test_unknown_issue_requires_a_live_exact_candidate_after_restart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state, origin = configured(tmp_path)
    client = Issues()
    operation = prepare(state, origin)

    def interrupt() -> None:
        raise RuntimeError("interrupted after verified response")

    with (
        pytest.raises(RuntimeError, match="verified response"),
        OperationExecutor(state, "interrupted", after_remote_hook=interrupt) as executor,
    ):
        execute_issue_operation(state, executor, client, operation.operation_id)
    with OperationExecutor(StateStore(state.path), "restart"):
        pass

    evidence = tmp_path / "evidence.json"
    assert (
        main(
            [
                "state",
                "resolve-unknown",
                "--database",
                str(tmp_path / "state.sqlite3"),
                "--operation-id",
                operation.operation_id,
                "--target-global-id",
                "101",
                "--target-issue-index",
                "7",
                "--observed-intent",
                str(evidence),
                "--evidence",
                "unverified",
            ]
        )
        == 2
    )
    assert "resolve-unknown-issue" in capsys.readouterr().out

    reopened = StateStore(tmp_path / "state.sqlite3")
    candidates = [
        ({"pull_request": {"merged": False}}, "pull request"),
        ({"id": 102}, "identity changed"),
        ({"number": 8}, "identity changed"),
        ({"user": {"id": 99, "login": "author-b"}}, "native issue author"),
        ({"body": "different remote body"}, "selected issue fields"),
    ]
    original = deepcopy(client.objects[7])
    for change, error in candidates:
        client.objects[7] = {**original, **change}
        with pytest.raises(OperationBlocked, match=error):
            resolve_unknown_issue_operation(
                reopened,
                client,
                operation.operation_id,
                target_global_id="101",
                target_issue_index=7,
            )
        assert reopened.get_operation(operation.operation_id).status == "outcome_unknown"

    client.objects[7] = original
    client.objects[8] = {**original, "id": 102, "number": 8}
    with pytest.raises(MappingConflict, match="verified create response"):
        resolve_unknown_issue_operation(
            reopened, client, operation.operation_id, target_global_id="102", target_issue_index=8
        )
    resolved = resolve_unknown_issue_operation(
        reopened,
        client,
        operation.operation_id,
        target_global_id="101",
        target_issue_index=7,
    )
    assert resolved.status == "confirmed"
    mapping = reopened.get_object_mapping(origin, "b")
    assert (mapping.target_global_id, mapping.target_issue_index) == ("101", 7)
    assert mapping.target_native_created_at == original["created_at"]
    assert client.posts == 1


@pytest.mark.parametrize("recorded_timestamp", [None, "2026-01-01T00:00:00Z"])
def test_unknown_issue_update_requires_the_mapped_timestamp(
    tmp_path: Path,
    recorded_timestamp: str | None,
) -> None:
    state, origin = configured(tmp_path)
    client = Issues()
    client.create_issue("org/repo", VALUES)
    client.lose_patch_response = True
    state.add_object_mapping(
        origin,
        "b",
        "org/repo",
        "101",
        target_issue_index=7,
        target_native_created_at=recorded_timestamp,
    )
    state.create_transfer_round("round", "a", "b", "org/repo")
    state.create_baseline(
        baseline_id="base",
        transfer_round_id="round",
        origin_id=origin,
        ruleset_name="gitea-issue-selected-fields",
        ruleset_version=1,
        baseline=VALUES,
        desired=VALUES,
        observed=VALUES,
        origin_created_at="2020-01-01T00:00:00Z",
        target_native_created_at=recorded_timestamp,
    )
    operation = prepare(
        state,
        origin,
        operation_type="update_issue",
        baseline_id="base",
        values={**VALUES, "body": "Changed on B"},
    )
    with OperationExecutor(state, "lost") as executor, pytest.raises(OperationBlocked):
        execute_issue_operation(state, executor, client, operation.operation_id)

    reopened = StateStore(tmp_path / "state.sqlite3")
    timestamp = client.objects[7]["created_at"]
    client.objects[7]["created_at"] = "2026-02-01T00:00:00Z"
    with pytest.raises(OperationBlocked, match="native .*creation time"):
        resolve_unknown_issue_operation(
            reopened,
            client,
            operation.operation_id,
            target_global_id="101",
            target_issue_index=7,
        )
    assert reopened.get_operation(operation.operation_id).status == "outcome_unknown"
    assert client.posts == client.patches == 1
    if recorded_timestamp is not None:
        client.objects[7]["created_at"] = timestamp
        resolved = resolve_unknown_issue_operation(
            reopened,
            client,
            operation.operation_id,
            target_global_id="101",
            target_issue_index=7,
        )
        assert resolved.status == "confirmed"
        assert reopened.get_object_mapping(origin, "b").target_native_created_at == timestamp


def test_issue_resolution_cli_reads_the_registered_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state, origin = configured(tmp_path)
    client = Issues()
    operation = prepare(state, origin)

    def interrupt() -> None:
        raise RuntimeError("interrupted after verified response")

    with (
        pytest.raises(RuntimeError, match="verified response"),
        OperationExecutor(state, "interrupted", after_remote_hook=interrupt) as executor,
    ):
        execute_issue_operation(state, executor, client, operation.operation_id)
    with OperationExecutor(StateStore(state.path), "restart"):
        pass

    unreadable = True
    revoke_during_read = False
    live_repository_id = 420
    repository = state.register_origin(OriginKey("a", "org/repo", "repository", "12"))
    state.add_object_mapping(repository.id, "b", "org/repo", "42")
    ProfileService(state).create(
        ConnectionProfile("b", "B", "https://b.invalid", "install-b", "bot")
    )
    with state.transaction() as connection:
        connection.execute(
            "UPDATE connection_profiles SET locally_approved=1 WHERE instance_key='b'"
        )
        identity = '{"account_id":"88","login":"bot","ca_digest":"system"}'
        connection.execute(
            "INSERT INTO connection_checks VALUES ('b',1,?,?, '1970-01-01')",
            (identity, identity),
        )

    def remote(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/api/v1/user":
            return httpx.Response(200, json={"id": 88, "login": "bot", "is_admin": True})
        if request.url.path == "/api/v1/repos/org/repo":
            return httpx.Response(200, json={"id": live_repository_id})
        assert str(request.url) == "https://b.invalid/api/v1/repos/org/repo/issues/7"
        if revoke_during_read:
            with state.transaction() as connection:
                connection.execute(
                    "UPDATE connection_profiles SET locally_approved=0 WHERE instance_key='b'"
                )
        return httpx.Response(200, json=[] if unreadable else client.objects[7])

    def issue_client(base_url: str, **kwargs: Any) -> GiteaIssueClient:
        return GiteaIssueClient(base_url, transport=httpx.MockTransport(remote), **kwargs)

    monkeypatch.setattr("gitferry.cli.GiteaIssueClient", issue_client)
    monkeypatch.setattr(
        "gitferry.cli.probe_connection",
        lambda *args, **kwargs: {
            "requires_approval": False,
            "login": "bot",
            "account_id": "88",
            "observed_identity": {"ca_digest": "system"},
            "evidence_digest": hashlib.sha256(identity.encode()).hexdigest(),
        },
    )
    monkeypatch.setattr("gitferry.cli.LocalReferences.token", lambda *args: "synthetic-token")
    monkeypatch.setattr("gitferry.cli.LocalReferences.tls", lambda *args: (True, "system"))
    monkeypatch.setenv("GITFERRY_GITEA_PASSWORD", "synthetic-password")
    args = [
        "state",
        "resolve-unknown-issue",
        "--database",
        str(tmp_path / "state.sqlite3"),
        "--operation-id",
        operation.operation_id,
        "--target-global-id",
        "101",
        "--target-issue-index",
        "7",
        "--username",
        "author-b",
    ]
    assert main(args) == 2
    assert "live repository differs" in capsys.readouterr().out
    assert state.get_operation(operation.operation_id).status == "outcome_unknown"

    live_repository_id = 42
    assert main(args) == 2
    assert '"status": "failed"' in capsys.readouterr().out
    assert state.get_operation(operation.operation_id).status == "outcome_unknown"

    unreadable = False
    revoke_during_read = True
    assert main(args) == 2
    assert "approval changed during reconciliation" in capsys.readouterr().out
    assert state.get_operation(operation.operation_id).status == "outcome_unknown"
    revoke_during_read = False
    with state.transaction() as connection:
        connection.execute(
            "UPDATE connection_profiles SET locally_approved=1 WHERE instance_key='b'"
        )
    assert main(args) == 0
    assert '"status": "confirmed"' in capsys.readouterr().out
