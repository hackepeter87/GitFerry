from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient
from gitferry.api import create_app
from gitferry.auth import AuthService
from gitferry.cli import build_parser
from gitferry.plan_cli import execute
from gitferry.state_store import StateStore
from test_plan_application import configured_plan


def _client(state: StateStore) -> tuple[TestClient, str]:
    auth = AuthService(state)
    auth.bootstrap_admin("synthetic.admin", "correct synthetic passphrase")
    client = TestClient(create_app(auth_service=auth), base_url="https://testserver")
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "synthetic.admin", "password": "correct synthetic passphrase"},
    )
    assert response.status_code == 200
    return client, client.cookies["gitferry_csrf"]


def test_plan_http_boundary_requires_admin_csrf_and_worker_for_queue(tmp_path: Path) -> None:
    state, request = configured_plan(tmp_path)
    client, csrf = _client(state)
    with client:
        assert client.get("/api/v1/plans").status_code == 200
        assert client.post("/api/v1/plans/prepare", json=request).status_code == 403
        headers = {"x-gitferry-csrf": csrf}
        prepared = client.post("/api/v1/plans/prepare", json=request, headers=headers)
        assert prepared.status_code == 200
        plan = prepared.json()
        queued = client.post(
            f"/api/v1/plans/{plan['plan_id']}/queue",
            json={"digest": plan["digest"]},
            headers=headers,
        )
        assert queued.status_code == 503
        assert "synthetic" not in queued.text


def test_plan_cli_uses_bounded_json_and_same_persisted_plan(tmp_path: Path, capsys) -> None:
    state, request = configured_plan(tmp_path)
    input_path = tmp_path / "selection.json"
    input_path.write_text(json.dumps(request), encoding="utf-8")
    args = build_parser().parse_args(
        ["plans", "prepare", "--input", str(input_path), "--database", str(state.path)]
    )
    assert execute(args) == 0
    plan = json.loads(capsys.readouterr().out)
    listed = build_parser().parse_args(["plans", "list", "--database", str(state.path)])
    assert execute(listed) == 0
    assert plan["plan_id"] in capsys.readouterr().out


def test_plan_cli_rejects_duplicate_json_keys(tmp_path: Path, capsys) -> None:
    state, _ = configured_plan(tmp_path)
    input_path = tmp_path / "duplicate.json"
    input_path.write_text('{"version":1,"version":1}', encoding="utf-8")
    args = build_parser().parse_args(
        ["plans", "prepare", "--input", str(input_path), "--database", str(state.path)]
    )
    assert execute(args) == 2
    assert "invalid or unavailable" in capsys.readouterr().out


def test_invalid_origin_is_a_bounded_client_error(tmp_path: Path) -> None:
    state, request = configured_plan(tmp_path)
    request["metadata"][0]["origin_id"] = "missing"
    client, csrf = _client(state)
    with client:
        response = client.post(
            "/api/v1/plans/prepare", json=request, headers={"x-gitferry-csrf": csrf}
        )
    assert response.status_code == 422
    assert "Traceback" not in response.text


def test_managed_worker_survives_http_client_disconnect(tmp_path: Path, monkeypatch) -> None:
    import threading
    import time

    from gitferry import api as api_module
    from gitferry.runtime import RuntimeContext, RuntimePaths
    from gitferry.state_store import TargetConfirmation
    from gitferry.transfer_plans import PlanService

    state, selection = configured_plan(tmp_path)
    selection["metadata"] = selection["metadata"][1:]
    auth = AuthService(state)
    auth.bootstrap_admin("synthetic.admin", "correct synthetic passphrase")
    entered, release = threading.Event(), threading.Event()
    calls = []

    class Adapter:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def preflight(self, plan):
            pass

        def apply(self, plan, executor):
            def write(_):
                calls.append("write")
                entered.set()
                assert release.wait(5), "test did not release the simulated remote write"
                return TargetConfirmation("101", 1)

            executor.execute(plan["operations"][0]["operation_id"], write)

    paths = RuntimePaths(state.path, tmp_path, tmp_path)
    monkeypatch.setenv("GITFERRY_RUNTIME_MANAGED", "1")
    monkeypatch.setattr(api_module, "initialize_runtime", lambda: RuntimeContext(paths, state))

    def adapter(*args, require_transport_trust: bool):
        assert require_transport_trust
        return Adapter()

    monkeypatch.setattr(api_module, "GiteaPlanAdapter", adapter)
    app = create_app(auth_service=auth)
    with TestClient(app, base_url="https://testserver") as server:
        browser = TestClient(app, base_url="https://testserver")
        login = browser.post(
            "/api/v1/auth/login",
            json={"username": "synthetic.admin", "password": "correct synthetic passphrase"},
        )
        assert login.status_code == 200
        headers = {"x-gitferry-csrf": browser.cookies["gitferry_csrf"]}
        plan = browser.post("/api/v1/plans/prepare", json=selection, headers=headers).json()
        response = browser.post(
            f"/api/v1/plans/{plan['plan_id']}/queue",
            json={"digest": plan["digest"]},
            headers=headers,
        )
        assert response.status_code == 200
        assert entered.wait(5)
        browser.close()
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = PlanService(state).get(plan["plan_id"])
            if result["status"] == "confirmed":
                break
            time.sleep(0.02)
        assert result["status"] == "confirmed"
        assert calls == ["write"]
        assert server.get("/readyz").status_code == 200
    assert not app.state.plan_worker.thread.is_alive()


def test_reconciliation_previews_then_rechecks_and_commits_only_current_proof(
    tmp_path: Path, monkeypatch
) -> None:
    from gitferry import plan_reconciliation
    from gitferry.plan_application import prepare_transfer_plan
    from gitferry.state_store import OriginKey, TargetConfirmation

    state, selection = configured_plan(tmp_path)
    repository = state.register_origin(OriginKey("source", "org/repo", "repository", "34"))
    state.add_object_mapping(repository.id, "target", "org/repo", "84")
    plan = prepare_transfer_plan(state, selection)
    issue = plan["operations"][0]
    operation_id = issue["operation_id"]
    timestamp = "2026-01-02T00:00:00Z"
    state.start_executor_session("interrupted")
    state.claim_operation(operation_id, "interrupted")
    state.record_verified_create_response(operation_id, TargetConfirmation("123", 8, timestamp))
    state.start_executor_session("restart", recover_abandoned=True)
    state.end_executor_session("restart")
    with state.transaction() as connection:
        connection.execute("UPDATE transfer_plans SET status='blocked'")

    checks = []

    def live_proof(store, reviewed, operation, native_id, issue_index, _references, _paths):
        assert store is state
        assert reviewed["digest"] == plan["digest"]
        assert operation.operation_id == operation_id
        assert (native_id, issue_index) == ("123", 8)
        checks.append((native_id, issue_index))
        return TargetConfirmation(native_id, issue_index, timestamp), "issue-author"

    monkeypatch.setattr(plan_reconciliation, "_live_proof", live_proof)
    client, csrf = _client(state)
    root = f"/api/v1/plans/{plan['plan_id']}"
    url = f"{root}/operations/{operation_id}/reconciliation"
    evidence_url = f"{root}/operations/{operation_id}/evidence"
    candidate = {"digest": plan["digest"], "target_global_id": "123", "target_issue_index": 8}
    headers = {"x-gitferry-csrf": csrf}
    with client:
        operations = client.get(root).json()["operations"]
        assert operations[0]["reconciliation"] == {"requires_issue_index": True}
        assert operations[1]["reconciliation"] is None
        assert client.get(evidence_url).json()["reconciliation"] is None
        assert client.post(f"{url}/preview", json=candidate).status_code == 403
        assert client.post(f"{url}/confirm", json=candidate, headers=headers).status_code == 422
        assert not checks
        response = client.post(f"{url}/preview", json=candidate, headers=headers)
        assert response.status_code == 200
        proof = response.json()
        assert proof["facts"]["title"] == "Example" and proof["author_login"] == "issue-author"
        assert state.get_operation(operation_id).status == "outcome_unknown"

        confirmation = {**candidate, "proof_digest": proof["proof_digest"]}
        issued, _signature = proof["proof_digest"].split(".", 1)
        forged = {**candidate, "proof_digest": issued + "." + "0" * 64}
        assert client.post(f"{url}/confirm", json=forged, headers=headers).status_code == 409
        assert state.get_operation(operation_id).status == "outcome_unknown"
        timestamp = "2026-01-03T00:00:00Z"
        response = client.post(f"{url}/confirm", json=confirmation, headers=headers)
        assert response.status_code == 409
        assert state.get_operation(operation_id).status == "outcome_unknown"
        timestamp = "2026-01-02T00:00:00Z"
        confirmed = client.post(f"{url}/confirm", json=confirmation, headers=headers)
        assert confirmed.status_code == 200
        step = confirmed.json()["operations"][0]
        assert step["status"] == "confirmed" and step["reconciliation"] is None
        assert state.get_object_mapping(issue["origin_id"], "target").target_global_id == "123"
        assert client.post(f"{url}/confirm", json=confirmation, headers=headers).status_code == 409
        assert checks == [("123", 8)] * 4
        evidence = client.get(evidence_url).json()
        assert evidence["reconciliation"] == {
            "created_at": state.operation_evidence(operation_id)["events"][-1]["created_at"]
        }
        assert proof["proof_digest"] not in str(evidence)

    event = StateStore(state.path).operation_evidence(operation_id)["events"][-1]
    assert event["reason"] == "explicit reconciliation"
    audit_digest = hashlib.sha256(proof["proof_digest"].encode()).hexdigest()
    assert audit_digest in event["evidence"]["evidence"]
    assert proof["proof_digest"] not in event["evidence"]["evidence"]


def test_reconciliation_rejects_a_replica_claimed_by_another_origin(tmp_path: Path) -> None:
    import pytest
    from gitferry.plan_application import prepare_transfer_plan
    from gitferry.state_store import MappingConflict, OriginKey, TargetConfirmation

    state, selection = configured_plan(tmp_path)
    issue = prepare_transfer_plan(state, selection)["operations"][0]
    operation_id = issue["operation_id"]
    state.start_executor_session("interrupted")
    state.claim_operation(operation_id, "interrupted")
    state.record_verified_create_response(operation_id, TargetConfirmation("123", 8))
    state.start_executor_session("restart", recover_abandoned=True)
    state.end_executor_session("restart")

    other = state.register_origin(OriginKey("source", "org/repo", "issue", "432", 11))
    state.check_reconciliation_target(operation_id, "123", 8)
    state.add_object_mapping(other.id, "target", "org/repo", "123", target_issue_index=8)
    with pytest.raises(MappingConflict, match="already has an object mapping"):
        state.check_reconciliation_target(operation_id, "123", 8)
    with pytest.raises(MappingConflict, match="already has an object mapping"):
        state.resolve_unknown_operation(
            operation_id,
            target_global_id="123",
            target_issue_index=8,
            observed_intent=issue["intent"],
            evidence="synthetic conflict",
        )
    assert state.get_operation(operation_id).status == "outcome_unknown"


def test_reconciliation_actions_explain_missing_create_response(tmp_path: Path) -> None:
    from gitferry.plan_api import _reconciliation_actions
    from gitferry.plan_application import prepare_transfer_plan
    from gitferry.state_store import OriginKey
    from gitferry.transfer_plans import PlanService

    state, selection = configured_plan(tmp_path)
    repo = state.register_origin(OriginKey("source", "org/repo", "repository", "34"))
    state.add_object_mapping(repo.id, "target", "org/repo", "84")
    plan = prepare_transfer_plan(state, selection)
    operation_id = plan["operations"][0]["operation_id"]
    state.start_executor_session("lost")
    state.claim_operation(operation_id, "lost")
    state.mark_outcome_unknown(operation_id, "response lost")
    with state.transaction() as connection:
        connection.execute("UPDATE transfer_plans SET status='blocked'")
    operations = _reconciliation_actions(state, PlanService(state).get(plan["plan_id"]))[
        "operations"
    ]
    assert operations[0]["reconciliation"] is None
    assert operations[0]["reconciliation_blocker"] == "create_response_unavailable"


def test_recovery_repository_id_uses_durable_origin_and_ignores_first_import_claim(
    tmp_path: Path,
) -> None:
    from gitferry.plan_application import PlanRequest, prepare_transfer_plan
    from gitferry.plan_reconciliation import _repository_id
    from gitferry.state_store import OriginKey

    state, selection = configured_plan(tmp_path)
    plan = prepare_transfer_plan(state, selection)
    issue = state.get_operation(plan["operations"][0]["operation_id"])
    origin = state.register_origin(OriginKey("source", "org/repo", "repository", "34"))
    state.add_object_mapping(origin.id, "target", "org/repo", "84")
    request = PlanRequest.model_validate(selection)
    assert _repository_id(state, request, issue) == "84"

    explicit = PlanRequest.model_validate(
        {
            **selection,
            "repositories": [
                {
                    "repository_origin_id": origin.id,
                    "repository": "org/repo",
                    "target_repository_id": "999",
                }
            ],
        }
    )
    assert _repository_id(state, explicit, issue) == "84"


def test_plan_operation_evidence_reads_selected_replica_and_saved_observation(
    tmp_path: Path,
) -> None:
    from gitferry.plan_application import prepare_transfer_plan
    from gitferry.state_store import OriginKey

    state, selection = configured_plan(tmp_path)
    plan = prepare_transfer_plan(state, selection)
    issue, comment = plan["operations"]
    other_origin = state.register_origin(OriginKey("source", "org/repo", "issue", "498", 8))
    other_plan = prepare_transfer_plan(
        state,
        {
            **selection,
            "round_key": "other-plan",
            "metadata": [{**selection["metadata"][1], "origin_id": other_origin.id}],
        },
    )
    other_operation_id = other_plan["operations"][0]["operation_id"]
    state.add_object_mapping(issue["origin_id"], "target", "org/repo", "123", target_issue_index=8)
    state.unblock_parent_operation(comment["operation_id"], issue["origin_id"])
    state.mark_operation_conflict(
        comment["operation_id"],
        conflict_type="comment_target_drift",
        reason="synthetic drift",
        evidence={"observed_state": {"body": "changed at target"}},
    )
    client, _ = _client(state)
    root = f"/api/v1/plans/{plan['plan_id']}/operations"
    with client:
        response = client.get(f"{root}/{comment['operation_id']}/evidence")
        assert response.status_code == 200
        details = response.json()
        assert details["origin"]["global_id"] == "200"
        assert details["target"] is None
        assert details["parent"]["target_global_id"] == "123"
        assert details["observation"]["facts"] == {"body": "changed at target"}
        assert client.get(f"{root}/{other_operation_id}/evidence").status_code == 404
    with TestClient(
        create_app(auth_service=AuthService(state)), base_url="https://testserver"
    ) as anonymous:
        assert anonymous.get(f"{root}/{comment['operation_id']}/evidence").status_code == 401
    with state.read_connection() as connection:
        query = connection.execute(
            "EXPLAIN QUERY PLAN SELECT evidence_json FROM operation_events "
            "WHERE operation_id=? ORDER BY event_id DESC LIMIT 1",
            (comment["operation_id"],),
        ).fetchone()[3]
    assert "operation_events_by_operation" in query
    assert state.get_operation(comment["operation_id"]).status == "conflict"


def test_raw_http_plan_preparation_cannot_omit_package_verification(tmp_path):
    state, request = configured_plan(tmp_path)
    client, csrf = _client(state)
    with client:
        for encoded in (
            {"package_ref": "unverified"},
            {"package_ref": "unverified", "package_digest": "a" * 64},
        ):
            response = client.post(
                "/api/v1/plans/prepare",
                json={**request, **encoded},
                headers={"x-gitferry-csrf": csrf},
            )
            assert response.status_code == 422
        assert client.get("/api/v1/plans").json() == []
    with state.read_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0


def test_http_plan_preparation_runs_outside_the_asgi_event_loop(tmp_path, monkeypatch):
    import asyncio

    import pytest
    from gitferry import plan_api

    state, request = configured_plan(tmp_path)
    actual_prepare = plan_api.prepare_operator_plan

    def observed_prepare(*args):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return actual_prepare(*args)

    monkeypatch.setattr(plan_api, "prepare_operator_plan", observed_prepare)
    client, csrf = _client(state)
    response = client.post("/api/v1/plans/prepare", json=request, headers={"x-gitferry-csrf": csrf})
    assert response.status_code == 200
