"""Exercise application plans in the target-only Linux container with real Gitea."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from gitferry.api import create_app
from gitferry.application_package import inspect_package
from gitferry.auth import AuthService
from gitferry.connection_probe import LocalReferences, approve_connection, probe_connection
from gitferry.connection_profiles import ConnectionProfile, ProfileService
from gitferry.gitea_plan_adapter import GiteaPlanAdapter
from gitferry.operations import OperationExecutor, RemoteWrite
from gitferry.package_archive import receive_package_archive
from gitferry.plan_application import prepare_transfer_plan
from gitferry.plan_runner import PlanRunner, _PlanExecutor
from gitferry.recovery import RecoveryError, create_backup, restore_backup
from gitferry.recovery_hold import activate_restored_runtime, restore_is_held
from gitferry.runtime import RuntimePaths
from gitferry.source_catalog import browse_source
from gitferry.state_store import OperationBlocked, OperationRecord, OriginKey, StateStore
from gitferry.transfer_plans import PlanService

ROOT = Path("/state/application-plans")
DATABASE = ROOT / "state.sqlite"
URL = "http://target:3000"
HTTPS = "https://localhost:34443"
ORG = "application-plan-lab"
REPOSITORY = ORG + "/selected"
ADMIN = "gitferry-admin"


def await_container_stop(boundary: str, operation: OperationRecord, plan: dict[str, Any]) -> None:
    marker = ROOT / (boundary.replace(":", "-") + ".boundary")
    pending = marker.with_suffix(".pending")
    pending.write_text(
        json.dumps(
            {
                "operation_id": operation.operation_id,
                "operation_type": operation.operation_type,
                "status": operation.status,
                "target_global_id": operation.target_global_id,
                "plan_id": plan["plan_id"],
                "plan_digest": plan["digest"],
            }
        )
    )
    pending.replace(marker)
    threading.Event().wait(45)
    raise RuntimeError("expected container termination was not observed")


def remote(method: str, path: str, *, username: str = ADMIN, **kwargs: Any) -> Any:
    password = os.environ[
        "GITFERRY_IT_ADMIN_PASSWORD" if username == ADMIN else "GITFERRY_IT_USER_PASSWORD"
    ]
    response = httpx.request(
        method,
        URL + "/api/v1" + path,
        auth=(username, password),
        timeout=20,
        trust_env=False,
        **kwargs,
    )
    response.raise_for_status()
    return response.json() if response.content else None


CREATE_TARGETS = {
    "issue": ("create_issue", "issues", 70),
    "label": ("create_label", "labels", 72),
    "release": ("create_release", "releases", 74),
    "attachment": ("upload_attachment", "issues/1/assets", 76),
    "release_asset": ("upload_release_asset", None, 78),
    "comment_attachment": ("upload_attachment", None, 80),
}


def recovery_selection(
    state: StateStore, request: dict[str, Any], case: str
) -> tuple[dict[str, Any], str, str]:
    kind, fault = case.rsplit("-", 1)
    operation_type, endpoint, base = CREATE_TARGETS[kind]
    name = f"recovery-{case}"
    native_id = str(base + (fault == "lost"))
    original_issue = request["metadata"][1]
    object_kind = "attachment" if kind == "comment_attachment" else kind
    fixture = (
        next(item for item in request["content"] if item["kind"] == object_kind)
        if kind != "issue"
        else original_issue
    )
    parent = fixture["values"].get("parent_origin_id")
    if kind == "comment_attachment":
        parent = request["metadata"][0]["origin_id"]
        comment = state.get_object_mapping(parent, "target")
        endpoint = f"issues/comments/{comment.target_global_id}/assets"
    origin = state.register_origin(
        OriginKey(
            "source",
            REPOSITORY,
            object_kind,
            native_id,
            issue_index=base + (fault == "lost") if kind == "issue" else None,
            parent_origin_id=parent,
        )
    )
    values = dict(fixture["values"])
    values["title" if kind == "issue" else "name"] = name
    if kind == "release":
        values["tag_name"] = name
    if object_kind in ("attachment", "release_asset"):
        values["name"] += ".txt"
        values["parent_origin_id"] = parent
    if kind == "release_asset":
        release = state.get_object_mapping(parent, "target")
        endpoint = f"releases/{release.target_global_id}/assets"
    operation = {**fixture, "origin_id": origin.id, "values": values}
    return (
        {
            **request,
            "round_key": case,
            "repositories": [],
            "metadata": [operation] if kind == "issue" else [],
            "content": [] if kind == "issue" else [operation],
        },
        operation_type,
        f"/api/v1/repos/{REPOSITORY}/{endpoint}",
    )


@contextmanager
def proxy(
    *,
    lost_create_path: str | None = None,
    preserve_origin: bool = False,
    lose_lfs_response: bool = False,
    record_reads: bool = False,
):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def forward(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            forwarded = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in ("host", "content-length", "connection")
            }
            if preserve_origin:
                # The approved TLS fixture has one fixed public origin. Gitea's
                # LFS action URLs must describe that origin, not its internal hop.
                forwarded.update(
                    {
                        "Host": "localhost:34443",
                        "X-Forwarded-Host": "localhost:34443",
                        "X-Forwarded-Proto": "https",
                    }
                )
            response = httpx.request(
                self.command,
                URL + self.path,
                content=body,
                headers=forwarded,
                timeout=30,
                trust_env=False,
                follow_redirects=False,
            )
            response_content = response.content
            if preserve_origin and response.headers.get("content-type", "").startswith(
                "application/json"
            ):
                response_content = response_content.replace(
                    b"http://target:3000/attachments/",
                    b"https://localhost:34443/attachments/",
                )
            drop_create_response = (
                lost_create_path == self.path
                and self.command == "POST"
                and response.status_code == 201
            )
            if record_reads:
                with (ROOT / "remote-request-count.log").open("a") as stream:
                    stream.write(self.command + "\n")
            if self.command in ("POST", "PATCH", "PUT", "DELETE"):
                with (ROOT / "remote-events.jsonl").open("a") as stream:
                    stream.write(
                        json.dumps(
                            {
                                "method": self.command,
                                "path": self.path,
                                "status": response.status_code,
                                **({"response_dropped": True} if drop_create_response else {}),
                                **(
                                    {"lfs_operation": json.loads(body).get("operation")}
                                    if body and self.path.endswith("/objects/batch")
                                    else {}
                                ),
                            }
                        )
                        + "\n"
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
            if (
                lose_lfs_response
                and self.command == "PUT"
                and "/info/lfs/objects/" in self.path
                and response.status_code in (200, 201, 204)
            ):
                marker = ROOT / "lfs-response-lost.json"
                with marker.open("w") as stream:
                    json.dump(
                        {"remote_status": response.status_code, "response_dropped": True}, stream
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if drop_create_response:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            self.send_response(response.status_code)
            self.send_header(
                "Content-Type", response.headers.get("content-type", "application/octet-stream")
            )
            self.send_header("Content-Length", str(len(response_content)))
            for header in ("WWW-Authenticate", "X-Total-Count", "Link"):
                if header in response.headers:
                    self.send_header(header, response.headers[header])
            self.end_headers()
            self.wfile.write(response_content)

        do_GET = do_POST = do_PUT = do_PATCH = forward

    server = ThreadingHTTPServer(("127.0.0.1", 34443), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(ROOT / "trusted.pem"), str(ROOT / "trusted.key"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if thread.is_alive():
            raise RuntimeError("plan TLS proxy did not stop")


def author(username: str) -> dict[str, str]:
    return {
        "realm_key": "synthetic-source",
        "login": username,
        "external_id": "source-" + username,
        "ou_path": "OU=Source",
    }


def backup_restore_check() -> dict[str, Any]:
    """Back up real plan evidence, restore it, then replay a confirmed plan safely."""
    live = ROOT / "backup-live"
    archive = ROOT / "backup-set"
    restored = ROOT / "backup-restored"
    for path in (live, archive, restored):
        shutil.rmtree(path, ignore_errors=True)
    state_dir = live / "state"
    packages = live / "packages"
    work = live / "work"
    for path in (state_dir, packages, work):
        path.mkdir(parents=True, mode=0o700)
        path.chmod(0o700)
    live_database = state_dir / "gitferry.sqlite3"
    with sqlite3.connect(DATABASE) as source, sqlite3.connect(live_database) as target:
        source.backup(target)
    shutil.copytree(ROOT / "packages", packages, dirs_exist_ok=True)
    shutil.copytree(ROOT / "work", work, dirs_exist_ok=True)

    preserved_tables = {
        "operations": "SELECT * FROM operations",
        "operation_events": "SELECT * FROM operation_events",
        "object_origins": "SELECT * FROM object_origins",
        "object_mappings": "SELECT * FROM object_mappings",
        "baselines": "SELECT * FROM baselines",
        "instances": "SELECT * FROM instances",
        "transfer_plans": "SELECT * FROM transfer_plans",
        "plan_steps": "SELECT * FROM plan_steps",
        "plan_events": "SELECT * FROM plan_events",
        "connection_profiles": "SELECT * FROM connection_profiles",
        "connection_profile_events": "SELECT * FROM connection_profile_events",
        "connection_checks": "SELECT * FROM connection_checks",
        "auth_events": "SELECT * FROM auth_events",
        "directory_configurations": "SELECT * FROM directory_configurations",
        "directory_configuration_events": "SELECT * FROM directory_configuration_events",
    }

    def table_state(database: Path) -> dict[str, list[str]]:
        with sqlite3.connect(database) as connection:
            return {
                table: sorted(
                    json.dumps(tuple(row), sort_keys=True, default=str)
                    for row in connection.execute(query)
                )
                for table, query in preserved_tables.items()
            }

    original_state = table_state(live_database)
    backup_result = create_backup(RuntimePaths(live_database, packages, work), archive)
    restored_result = restore_backup(archive, restored)
    restored_database = restored / "state" / "gitferry.sqlite3"
    paths_exist = (
        restored_database.is_file()
        and (restored / "packages").is_dir()
        and (restored / "work").is_dir()
    )
    held_before_activation = restore_is_held(restored_database)
    held_ready_status = False
    environment = {
        "GITFERRY_RUNTIME_MANAGED": "1",
        # This plan worker uses one synthetic filesystem volume, not the
        # production split-mount contract. The dedicated mount probe covers that.
        "GITFERRY_DATA_MOUNT": "",
        "GITFERRY_STATE_DB": str(restored_database),
        "GITFERRY_PACKAGE_DIR": str(restored / "packages"),
        "GITFERRY_WORK_DIR": str(restored / "work"),
        "GITFERRY_SECRET_DIR": str(ROOT / "secrets"),
        "GITFERRY_CA_DIR": str(ROOT),
    }
    from unittest.mock import patch

    before_held_status = (ROOT / "remote-events.jsonl").read_bytes()
    with patch.dict(os.environ, environment):
        with TestClient(create_app()) as app:
            ready = app.get("/readyz")
            held_ready_status = (
                ready.status_code == 200
                and ready.json().get("status") == "ready"
                and ready.json().get("restoreHeld") is True
            )
            held_status_no_remote_writes = (
                ROOT / "remote-events.jsonl"
            ).read_bytes() == before_held_status
        activate_restored_runtime(restored_database)

    restored_state = StateStore(restored_database)
    state_preserved = original_state == table_state(restored_database)
    with restored_state.read_connection() as connection:
        statuses = {
            row[0]: row[1]
            for row in connection.execute("SELECT status,count(*) FROM operations GROUP BY status")
        }
    plan_id = (ROOT / "initial-plan-id").read_text()
    before_events = (ROOT / "remote-events.jsonl").read_bytes()
    plan = PlanService(restored_state)
    replayed = PlanRunner(
        plan,
        lambda _: GiteaPlanAdapter(
            restored_state,
            RuntimePaths(restored_database, restored / "packages", restored / "work"),
            LocalReferences(ROOT / "secrets", ROOT),
        ),
    ).run(plan_id)
    with restored_state.read_connection() as connection:
        unknown = connection.execute(
            "SELECT operation_id FROM operations WHERE status='outcome_unknown' "
            "ORDER BY operation_id LIMIT 1"
        ).fetchone()
    unknown_replay_blocked = False

    def no_write(_intent):
        raise AssertionError("restored ambiguous write was sent to the adapter")

    if unknown is not None:
        with OperationExecutor(restored_state, "restore-unknown-check") as executor:
            try:
                executor.execute(unknown["operation_id"], no_write)
            except OperationBlocked as exc:
                unknown_replay_blocked = "reconciliation required" in str(exc)
    no_remote_writes = (ROOT / "remote-events.jsonl").read_bytes() == before_events
    corrupt_target = ROOT / "backup-corrupt-restore"
    (archive / "backup.json.sha256").write_bytes(b"corrupt synthetic backup digest\n")
    rejected_corruption = False
    try:
        restore_backup(archive, corrupt_target)
    except RecoveryError:
        rejected_corruption = not corrupt_target.exists()
    return {
        "status": "passed",
        "unknown_replay_blocked": unknown_replay_blocked,
        "corrupt_restore_refused_without_publication": rejected_corruption,
        "backup_status": backup_result["status"],
        "restore_status": restored_result["status"],
        "activation_required": restored_result["activation_required"],
        "paths_exist": paths_exist,
        "held_before_activation": held_before_activation,
        "held_ready_status": held_ready_status,
        "held_status_no_remote_writes": held_status_no_remote_writes,
        "state_preserved": state_preserved,
        "confirmed_operations": statuses.get("confirmed", 0),
        "outcome_unknown_operations": statuses.get("outcome_unknown", 0),
        "same_id_replay_confirmed": replayed["status"] == "confirmed"
        and replayed["plan_id"] == plan_id,
        "remote_writes_unchanged": no_remote_writes,
    }


def initialize(state: StateStore) -> dict[str, Any]:
    for directory in (ROOT / "work", ROOT / "packages"):
        directory.mkdir(mode=0o700, exist_ok=True)
    secrets = ROOT / "secrets"
    secrets.mkdir(mode=0o700, exist_ok=True)
    for username in (ADMIN, "issue-author", "comment-author"):
        token = remote(
            "POST",
            f"/users/{username}/tokens",
            username=username,
            json={"name": "application-plan-probe", "scopes": ["all"]},
        )
        path = secrets / username
        path.write_text(token["sha1"])
        path.chmod(0o600)
    profiles = ProfileService(state)
    profiles.create(
        ConnectionProfile(
            "target", "Synthetic target", HTTPS, "target-plan-install", ADMIN, "trusted.pem"
        )
    )
    references = LocalReferences(secrets, ROOT)
    evidence = probe_connection(profiles, "target", expected_revision=1, references=references)
    approve_connection(
        profiles, "target", expected_revision=1, evidence_digest=evidence["evidence_digest"]
    )
    state.register_instance(
        "source", "Synthetic source", "https://source.invalid", "source-plan-install"
    )
    state.register_realm("synthetic-source", "Source realm", "synthetic-directory")
    for username in ("issue-author", "comment-author"):
        target = remote("GET", f"/users/{username}")
        state.confirm_identity_binding(
            binding_id=username,
            source_realm_key="synthetic-source",
            source_login=username,
            source_external_id="source-" + username,
            source_ou_path="OU=Source",
            target_instance_key="target",
            target_account_id=target["id"],
            target_login=username,
            mapping_version=1,
        )
    organization = state.register_origin(OriginKey("source", ORG, "organization", "50"))
    repository = state.register_origin(OriginKey("source", REPOSITORY, "repository", "51"))
    team = state.register_origin(OriginKey("source", ORG, "team", "52"))
    issue = state.register_origin(OriginKey("source", REPOSITORY, "issue", "53", 1))
    comment = state.register_origin(
        OriginKey("source", REPOSITORY, "comment", "54", parent_origin_id=issue.id)
    )
    # Only the archive crosses the boundary. The receiver has no source connection.
    package = receive_package_archive(
        Path("/package/application-plan.zip"), ROOT / "packages" / "initial"
    )
    selected = package.document["repositories"][0]
    if selected["repository"] != REPOSITORY or package.document["recipient"] != {
        "instance_key": "target",
        "installation_marker": "target-plan-install",
    }:
        raise RuntimeError("received package scope or target disagrees with the local plan")
    payload = selected["bundle"]
    bundle = {"member": payload["path"], "sha256": payload["sha256"], "size": payload["size"]}
    origins: dict[tuple[str, str], str] = {("issue", "53"): issue.id}
    for item in package.document.get("content", []):
        if item["kind"] not in ("label", "release"):
            continue
        portable = item["origin"]
        record = state.register_origin(
            OriginKey(
                portable["instance_key"],
                portable["repository"],
                portable["object_type"],
                portable["global_id"],
            )
        )
        origins[(portable["object_type"], portable["global_id"])] = record.id
    for item in package.document.get("content", []):
        if item["kind"] not in ("attachment", "release_asset"):
            continue
        portable = item["origin"]
        parent = item["parent_origin"]
        record = state.register_origin(
            OriginKey(
                portable["instance_key"],
                portable["repository"],
                portable["object_type"],
                portable["global_id"],
                parent_origin_id=origins[(parent["object_type"], parent["global_id"])],
            )
        )
        origins[(portable["object_type"], portable["global_id"])] = record.id
    content = []
    for item in package.document.get("content", []):
        values = item.get("values")
        if item["kind"] in ("attachment", "release_asset"):
            parent = item["parent_origin"]
            values = {
                "name": item["name"],
                "size": item["file"]["size"],
                "sha256": item["file"]["sha256"],
                "media_type": item["media_type"],
                "member": item["file"]["path"],
                "parent_origin_id": origins[(parent["object_type"], parent["global_id"])],
            }
        content.append(
            {
                "origin_id": origins[(item["origin"]["object_type"], item["origin"]["global_id"])],
                "repository": item["repository"],
                "kind": item["kind"],
                "values": values,
                **({"author": item["author"]} if "author" in item else {}),
            }
        )
    for assignment in package.document.get("label_assignments", []):
        issue_origin = assignment["issue_origin"]
        label_origins = assignment["label_origins"]
        content.append(
            {
                "origin_id": origins[(issue_origin["object_type"], issue_origin["global_id"])],
                "repository": assignment["repository"],
                "kind": "label_assignment",
                "values": {
                    "label_origin_ids": [
                        origins[(label["object_type"], label["global_id"])]
                        for label in label_origins
                    ]
                },
            }
        )
    request = {
        "version": 1,
        "target_instance_key": "target",
        "round_key": "initial",
        "package_ref": "initial",
        "repositories": [
            {
                "organization_origin_id": organization.id,
                "organization": ORG,
                "repository_origin_id": repository.id,
                "repository": REPOSITORY,
                "teams": [
                    {
                        "origin_id": team.id,
                        "name": "writers",
                        "permission": "write",
                        "members": [
                            {"binding_id": name, "role": "write"}
                            for name in ("issue-author", "comment-author")
                        ],
                    }
                ],
                "bundle": bundle,
            }
        ],
        "metadata": [
            {
                "origin_id": comment.id,
                "repository": REPOSITORY,
                "author": author("comment-author"),
                "values": {"body": "Fähre 🚢\n**Kommentar**"},
            },
            {
                "origin_id": issue.id,
                "repository": REPOSITORY,
                "author": author("issue-author"),
                "values": {
                    "title": "Application plan",
                    "body": "Issue body",
                    "state": "open",
                    "labels": [],
                },
            },
        ],
        "content": content,
        "author_credential_refs": {name: name for name in ("issue-author", "comment-author")},
    }
    (ROOT / "request.json").write_text(json.dumps(request))
    return prepare_transfer_plan(state, request)


def isolated() -> bool:
    try:
        with socket.create_connection(("source", 3000), timeout=2):
            return False
    except OSError:
        return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode",
        choices=(
            "initial",
            "cancel-after-write",
            "interrupt-parent",
            "replay",
            "confirmed-repackage",
            "crash",
            "lost",
            "asset-lost",
            "interrupt-create",
            "metadata-update",
            "metadata-drift",
            "label-collision",
            "release-collision",
            "release-target-collision",
            "release-target-update",
            "metadata-omission",
            "resume",
            "repackage",
            "resolve",
            "browse",
            "backup-restore-check",
        ),
    )
    parser.add_argument("--case", default="initial")
    parser.add_argument("--target-object-id")
    parser.add_argument("--target-issue-index", type=int)
    parser.add_argument("--cancel-after", choices=("create_organization", "create_issue"))
    parser.add_argument(
        "--pause-at",
        choices=(
            "before:create_repository",
            "before:push_git_bundle",
            "confirmed:push_git_bundle",
            "before:create_issue",
            "confirmed:create_comment",
        ),
    )
    args = parser.parse_args()
    state = StateStore(DATABASE)
    crash_operation = "create_comment" if args.mode == "crash" else None
    selected_request = None
    lost_create_path = {
        "lost": f"/api/v1/repos/{REPOSITORY}/issues/1/comments",
        "asset-lost": f"/api/v1/repos/{REPOSITORY}/issues/1/assets",
    }.get(args.mode)
    if args.mode == "interrupt-create":
        request = json.loads((ROOT / "request.json").read_text())
        selected_request, operation_type, path = recovery_selection(state, request, args.case)
        if args.case.endswith("-crash"):
            crash_operation = operation_type
        elif args.case.endswith("-lost"):
            lost_create_path = path
        else:
            raise ValueError("unexpected interruption mode")
    if args.mode in ("cancel-after-write", "interrupt-parent"):
        request = json.loads((ROOT / "request.json").read_text())
        suffix = "cancel" if args.mode == "cancel-after-write" else "interrupted"
        issue_id, comment_id = (90, 91) if suffix == "cancel" else (92, 93)
        issue_origin = state.register_origin(
            OriginKey("source", REPOSITORY, "issue", str(issue_id), issue_id)
        )
        comment_origin = state.register_origin(
            OriginKey(
                "source",
                REPOSITORY,
                "comment",
                str(comment_id),
                parent_origin_id=issue_origin.id,
            )
        )
        request["round_key"] = "plan-boundary-" + suffix
        request["repositories"] = []
        request["content"] = []
        request["metadata"] = [
            {
                "origin_id": comment_origin.id,
                "repository": REPOSITORY,
                "author": author("comment-author"),
                "values": {"body": "boundary-proof-" + suffix},
            },
            {
                "origin_id": issue_origin.id,
                "repository": REPOSITORY,
                "author": author("issue-author"),
                "values": {
                    "title": "Boundary proof " + suffix,
                    "body": "Synthetic parent for restart evidence",
                    "state": "open",
                    "labels": [],
                },
            },
        ]
        (ROOT / (args.case + "-request.json")).write_text(json.dumps(request))
        selected_request = request
        if args.mode == "interrupt-parent":
            crash_operation = "create_issue"
    with proxy(lost_create_path=lost_create_path, preserve_origin=True):
        if args.mode == "backup-restore-check":
            print(json.dumps(backup_restore_check()))
            return
        if args.mode == "browse":
            service = ProfileService(state)
            refs = LocalReferences(ROOT / "secrets", ROOT)
            result = {}
            for kind, organization in (("organizations", None), ("repositories", ORG)):
                result[kind] = browse_source(
                    service,
                    "target",
                    expected_revision=service.get("target").revision,
                    kind=kind,
                    organization=organization,
                    page=1,
                    references=refs,
                )
            print(json.dumps(result))
            return
        if args.mode == "initial":
            plan = initialize(state)
        elif args.mode == "confirmed-repackage":
            receive_package_archive(
                Path("/package/application-plan.zip"),
                ROOT / "packages" / "confirmed-repackage",
            )
            request = json.loads((ROOT / "request.json").read_text())
            request["round_key"] = "confirmed-repackage"
            request["package_ref"] = "confirmed-repackage"
            plan = prepare_transfer_plan(state, request)
        elif args.mode in ("interrupt-create", "cancel-after-write", "interrupt-parent"):
            if selected_request is None:
                raise RuntimeError("boundary case has no prepared request")
            (ROOT / f"{args.case}-request.json").write_text(json.dumps(selected_request))
            plan = prepare_transfer_plan(state, selected_request)
        elif args.mode == "asset-lost":
            request = json.loads((ROOT / "request.json").read_text())
            issue_origin_id = request["metadata"][1]["origin_id"]
            origin = state.register_origin(
                OriginKey(
                    "source",
                    REPOSITORY,
                    "attachment",
                    "61",
                    parent_origin_id=issue_origin_id,
                )
            )
            source_asset = next(item for item in request["content"] if item["kind"] == "attachment")
            request["content"] = [
                {
                    **source_asset,
                    "origin_id": origin.id,
                    "values": {
                        **source_asset["values"],
                        "name": "lost-response-proof.txt",
                    },
                }
            ]
            request["metadata"] = []
            request["repositories"] = []
            request["round_key"] = "asset-lost"
            (ROOT / "asset-lost-request.json").write_text(json.dumps(request))
            plan = prepare_transfer_plan(state, request)
        elif args.mode == "metadata-update":
            request = json.loads((ROOT / "request.json").read_text())
            request["metadata"] = []
            request["repositories"] = []
            request["round_key"] = "metadata-update"
            state.create_transfer_round("metadata-update-round", "source", "target", REPOSITORY)
            updates = []
            for item in request["content"]:
                if item["kind"] not in ("label", "release"):
                    continue
                baseline_id = "metadata-update-" + item["kind"]
                changed = dict(item["values"])
                if item["kind"] == "label":
                    changed.update(color="224466", description="Portable label updated on target")
                    ruleset = "gitea-label-fields"
                else:
                    changed.update(name="Portable release updated", body="Updated release notes")
                    ruleset = "gitea-release-fields"
                state.create_baseline(
                    baseline_id=baseline_id,
                    transfer_round_id="metadata-update-round",
                    origin_id=item["origin_id"],
                    ruleset_name=ruleset,
                    ruleset_version=1,
                    baseline=item["values"],
                    desired=changed,
                    observed=item["values"],
                    origin_created_at=None,
                    target_native_created_at=state.get_object_mapping(
                        item["origin_id"], "target"
                    ).target_native_created_at,
                )
                updates.append({**item, "baseline_id": baseline_id, "values": changed})
            request["content"] = updates
            (ROOT / "metadata-update-request.json").write_text(json.dumps(request))
            plan = prepare_transfer_plan(state, request)
        elif args.mode == "metadata-drift":
            request = json.loads((ROOT / "metadata-update-request.json").read_text())
            request["round_key"] = "metadata-drift"
            label = next(item for item in request["content"] if item["kind"] == "label")
            previous = dict(label["values"])
            desired = {**previous, "color": "445566", "description": "Desired second update"}
            state.create_transfer_round("metadata-drift-round", "source", "target", REPOSITORY)
            state.create_baseline(
                baseline_id="metadata-drift-label",
                transfer_round_id="metadata-drift-round",
                origin_id=label["origin_id"],
                ruleset_name="gitea-label-fields",
                ruleset_version=1,
                baseline=previous,
                desired=desired,
                observed=previous,
                origin_created_at=None,
                target_native_created_at=None,
            )
            label["baseline_id"] = "metadata-drift-label"
            label["values"] = desired
            request["content"] = [label]
            mapping = state.get_object_mapping(label["origin_id"], "target")
            remote(
                "PATCH",
                f"/repos/{REPOSITORY}/labels/{mapping.target_global_id}",
                json={
                    "name": previous["name"],
                    "color": "778899",
                    "description": "Foreign drift",
                },
            )
            (ROOT / "metadata-drift-request.json").write_text(json.dumps(request))
            plan = prepare_transfer_plan(state, request)
        elif args.mode in ("label-collision", "release-collision"):
            request = json.loads((ROOT / "request.json").read_text())
            kind = "label" if args.mode == "label-collision" else "release"
            source = next(item for item in request["content"] if item["kind"] == kind)
            origin = state.register_origin(
                OriginKey("source", REPOSITORY, kind, "62" if kind == "label" else "63")
            )
            request["repositories"] = []
            request["metadata"] = []
            request["content"] = [{**source, "origin_id": origin.id}]
            request["round_key"] = args.mode
            (ROOT / (args.mode + "-request.json")).write_text(json.dumps(request))
            plan = prepare_transfer_plan(state, request)
        elif args.mode == "release-target-collision":
            request = json.loads((ROOT / "request.json").read_text())
            source = next(item for item in request["content"] if item["kind"] == "release")
            origin = state.register_origin(OriginKey("source", REPOSITORY, "release", "64"))
            request["repositories"] = []
            request["metadata"] = []
            request["content"] = [
                {
                    **source,
                    "origin_id": origin.id,
                    "values": {
                        **source["values"],
                        "tag_name": "wrong-target",
                        "name": "Wrong target release",
                    },
                }
            ]
            request["round_key"] = "release-target-collision"
            plan = prepare_transfer_plan(state, request)
        elif args.mode == "release-target-update":
            request = json.loads((ROOT / "metadata-update-request.json").read_text())
            release = next(item for item in request["content"] if item["kind"] == "release")
            release["values"] = {**release["values"], "target_commitish": "wrong-target"}
            request["content"] = [release]
            request["round_key"] = "release-target-update"
            plan = prepare_transfer_plan(state, request)
        elif args.mode == "metadata-omission":
            request = json.loads((ROOT / "request.json").read_text())
            request["repositories"] = []
            # Retain one already-confirmed non-asset object so the plan remains
            # a real replay while all portable metadata classes are omitted.
            request["metadata"] = request["metadata"][:1]
            request["content"] = []
            request["round_key"] = "metadata-omission"
            plan = prepare_transfer_plan(state, request)
        elif args.mode in ("crash", "lost"):
            request = json.loads((ROOT / "request.json").read_text())
            parent = request["metadata"][1]["origin_id"]
            origin = state.register_origin(
                OriginKey(
                    "source",
                    REPOSITORY,
                    "comment",
                    "55" if args.mode == "crash" else "56",
                    parent_origin_id=parent,
                )
            )
            request["metadata"] = [
                {
                    "origin_id": origin.id,
                    "repository": REPOSITORY,
                    "author": author("comment-author"),
                    "values": {"body": args.mode + " comment"},
                }
            ]
            request["repositories"] = []
            request["content"] = []
            request["round_key"] = args.mode
            (ROOT / (args.mode + "-request.json")).write_text(json.dumps(request))
            plan = prepare_transfer_plan(state, request)
        elif args.mode == "repackage":
            request = json.loads((ROOT / (args.case + "-request.json")).read_text())
            request["round_key"] += "-repackaged"
            try:
                prepare_transfer_plan(state, request)
            except OperationBlocked:
                print(json.dumps({"blocked": True, "isolated": isolated()}))
                return
            raise RuntimeError("new packaging bypassed an unknown operation")
        else:
            plan = PlanService(state).get((ROOT / (args.case + "-plan-id")).read_text())
        if args.mode == "resolve":
            if not args.target_object_id:
                raise ValueError("explicit operator-selected target object ID required")
            endpoint = (
                f"/api/v1/plans/{plan['plan_id']}/operations/"
                f"{plan['operations'][0]['operation_id']}/reconciliation"
            )
            auth = AuthService(state)
            password = os.environ["GITFERRY_IT_USER_PASSWORD"]
            if not auth.bootstrap_completed():
                auth.bootstrap_admin("synthetic.operator", password)
            os.environ["GITFERRY_RUNTIME_MANAGED"] = "0"
            os.environ["GITFERRY_SECRET_DIR"] = str(ROOT / "secrets")
            os.environ["GITFERRY_CA_DIR"] = str(ROOT)
            with TestClient(create_app(auth_service=auth), base_url="https://testserver") as api:
                login = api.post(
                    "/api/v1/auth/login",
                    json={"username": "synthetic.operator", "password": password},
                )
                login.raise_for_status()
                headers = {"x-gitferry-csrf": api.cookies["gitferry_csrf"]}
                candidate = {"digest": plan["digest"], "target_global_id": args.target_object_id}
                if args.target_issue_index is not None:
                    candidate["target_issue_index"] = args.target_issue_index
                result = api.post(f"{endpoint}/preview", json=candidate, headers=headers)
                if result.status_code == 409:
                    print(
                        json.dumps(
                            {"rejected": True, "plan": PlanService(state).get(plan["plan_id"])}
                        )
                    )
                    return
                result.raise_for_status()
                preview = result.json()
                checked = api.get(f"/api/v1/plans/{plan['plan_id']}").json()
                if checked["operations"][0]["status"] != "outcome_unknown":
                    raise RuntimeError("preview changed the operation status")
                operation_type = checked["operations"][0]["operation_type"]
                if operation_type in (
                    "create_comment",
                    "upload_attachment",
                    "upload_release_asset",
                ):
                    if not preview["parent_global_id"]:
                        raise RuntimeError("proof lacks the verified native parent")
                if operation_type in ("upload_attachment", "upload_release_asset"):
                    if len(preview["facts"].get("sha256", "")) != 64:
                        raise RuntimeError("asset proof lacks a verified byte digest")
                if operation_type in ("create_issue", "create_comment", "create_release"):
                    author_login = (
                        "comment-author" if operation_type == "create_comment" else "issue-author"
                    )
                    if preview["author_login"] != author_login:
                        raise RuntimeError("proof lacks the verified native author")
                if (
                    operation_type == "create_release"
                    and len(preview["facts"].get("tag_oid", "")) != 40
                ):
                    raise RuntimeError("release proof lacks the verified Git tag object")
                if (
                    operation_type == "create_issue"
                    and preview["target_issue_index"] != args.target_issue_index
                ):
                    raise RuntimeError("issue proof lacks the verified repository index")
                applied = api.post(
                    f"{endpoint}/confirm",
                    json={**candidate, "proof_digest": preview["proof_digest"]},
                    headers=headers,
                )
                applied.raise_for_status()
                if applied.json()["operations"][0]["status"] != "confirmed":
                    raise RuntimeError("target proof did not confirm the operation")
            plan = PlanService(state).get(plan["plan_id"])
        (ROOT / (args.case + "-plan-id")).write_text(plan["plan_id"])
        plan_service = PlanService(state)
        if plan["status"] not in ("running", "preflighting", "confirmed"):
            plan_service.queue(plan["plan_id"], plan["digest"])

        cancel_requested = False

        def crash() -> None:
            nonlocal cancel_requested
            with state.read_connection() as connection:
                executing = connection.execute(
                    "SELECT operation_id,operation_type FROM operations WHERE status='executing'"
                ).fetchone()
            if (
                crash_operation is not None
                and executing
                and executing["operation_type"] == crash_operation
            ):
                if args.mode == "interrupt-parent":
                    await_container_stop(
                        "interrupt-parent", state.get_operation(executing["operation_id"]), plan
                    )
                os._exit(91)
            cancel_after = args.cancel_after or (
                "create_issue" if args.mode == "cancel-after-write" else None
            )
            if not cancel_requested and executing and cancel_after == executing["operation_type"]:
                plan_service.cancel(plan["plan_id"])
                cancel_requested = True

        paths = RuntimePaths(DATABASE, ROOT / "packages", ROOT / "work")
        runner = PlanRunner(
            plan_service,
            lambda _: GiteaPlanAdapter(state, paths, LocalReferences(ROOT / "secrets", ROOT)),
            after_remote_hook=(
                crash
                if crash_operation is not None
                or args.cancel_after
                or args.mode == "cancel-after-write"
                else None
            ),
        )
        if args.pause_at:
            original = _PlanExecutor.execute

            def checkpoint(executor, operation_id: str, remote_write: RemoteWrite):
                current = state.get_operation(operation_id)
                if (
                    current.status in {"prepared", "blocked_parent"}
                    and args.pause_at == f"before:{current.operation_type}"
                ):
                    await_container_stop(args.pause_at, current, plan)
                result = original(executor, operation_id, remote_write)
                if (
                    current.status != "confirmed"
                    and result.status == "confirmed"
                    and args.pause_at == f"confirmed:{result.operation_type}"
                ):
                    await_container_stop(args.pause_at, result, plan)
                return result

            with patch.object(_PlanExecutor, "execute", checkpoint):
                plan_result = runner.run(plan["plan_id"])
        else:
            plan_result = runner.run(plan["plan_id"])
        print(
            json.dumps(
                {
                    "plan": plan_result,
                    "isolated": isolated(),
                    "package_digest": inspect_package(ROOT / "packages" / "initial").digest_sha256,
                }
            )
        )


if __name__ == "__main__":
    main()
