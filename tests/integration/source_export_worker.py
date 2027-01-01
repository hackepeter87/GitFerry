"""Run a real source-only capture inside the source-network container."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import plan_worker
from browser_runtime import (
    hold_at_interruption_boundary,
    process_exited,
    read_cancellation_boundary,
    serve,
    wait_for_cancellation,
)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi.testclient import TestClient
from gitferry.api import create_app
from gitferry.application_package import inspect_package
from gitferry.auth import AuthService
from gitferry.connection_probe import LocalReferences, approve_connection, probe_connection
from gitferry.connection_profiles import ConnectionProfile, ProfileService
from gitferry.inventory_jobs import InventoryJobs
from gitferry.runtime import RuntimePaths
from gitferry.source_export_jobs import SourceExportJobs
from gitferry.source_exports import SourceExports
from gitferry.state_store import OperationBlocked, OperationRecord, StateStore, TargetConfirmation
from gitferry.transport_trust import TransportTrust
from native_browser_fixture import seed as seed_native_browser

ROOT = Path("/state/source-export")
DATABASE = ROOT / "state" / "state.sqlite3"
PACKAGE_DIR = ROOT / "packages"
WORK_DIR = ROOT / "work"
REPOSITORY = "source-export-lab/selected"
SOURCE = "source"
RECIPIENT = "target"


def _source_request(
    method: str, path: str, *, username: str = "issue-author", **kwargs: Any
) -> httpx.Response:
    response = httpx.request(
        method,
        "http://source:3000/api/v1" + path,
        auth=(username, os.environ["GITFERRY_IT_USER_PASSWORD"]),
        timeout=20,
        trust_env=False,
        **kwargs,
    )
    response.raise_for_status()
    return response


def _token() -> str:
    supplied = Path("/tmp/source-export-admin-token")
    if supplied.is_file():
        return supplied.read_text(encoding="ascii").strip()
    value = _source_request(
        "POST",
        "/users/issue-author/tokens",
        json={"name": "source-export-probe", "scopes": ["all"]},
    ).json()
    return str(value["sha1"])


def _admin_request(token: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
    headers = dict(kwargs.pop("headers", {}))
    headers["Authorization"] = "token " + token
    response = httpx.request(
        method,
        "http://source:3000/api/v1" + path,
        headers=headers,
        timeout=20,
        trust_env=False,
        **kwargs,
    )
    response.raise_for_status()
    return response


def _setup_source_repository(token: str) -> None:
    """Create the bounded source fixture before capture begins."""
    _admin_request(
        token,
        "POST",
        "/orgs",
        json={"username": "source-export-lab", "visibility": "private"},
    )
    reader_team = _admin_request(
        token,
        "POST",
        "/orgs/source-export-lab/teams",
        json={
            "name": "reader",
            "permission": "read",
            "units_map": {"repo.code": "read", "repo.issues": "read"},
        },
    ).json()
    writer_team = _admin_request(
        token,
        "POST",
        "/orgs/source-export-lab/teams",
        json={
            "name": "writer",
            "permission": "write",
            "units_map": {"repo.code": "write", "repo.issues": "write", "repo.releases": "write"},
        },
    ).json()
    _admin_request(
        token,
        "POST",
        "/orgs/source-export-lab/repos",
        json={"name": "selected", "private": True, "auto_init": True},
    )
    for team_id, username in (
        (reader_team["id"], "issue-author"),
        (writer_team["id"], "comment-author"),
    ):
        _admin_request(token, "PUT", f"/teams/{team_id}/members/{username}")
        _admin_request(token, "PUT", f"/teams/{team_id}/repos/source-export-lab/selected")
    for name in ("selected-extra", "not-selected"):
        _admin_request(
            token,
            "POST",
            "/orgs/source-export-lab/repos",
            json={"name": name, "private": True, "auto_init": True},
        )
        for team_id in (reader_team["id"], writer_team["id"]):
            _admin_request(token, "PUT", f"/teams/{team_id}/repos/source-export-lab/selected-extra")


def _service() -> SourceExports:
    state = StateStore(DATABASE)
    return SourceExports(
        state,
        RuntimePaths(DATABASE, PACKAGE_DIR, WORK_DIR),
        LocalReferences(ROOT / "secrets", ROOT / "ca"),
    )


def _ensure_signing_key() -> Path:
    path = ROOT / "transport-signing-key.pem"
    if not path.exists():
        private = Ed25519PrivateKey.generate()
        path.write_bytes(
            private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        path.chmod(0o600)
        public_path = ROOT / "transport-public-key.pem"
        public_path.write_bytes(
            private.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        public_path.chmod(0o644)
    os.environ["GITFERRY_SIGNING_KEY_FILE"] = str(path)
    return path


def approve_legacy_return_variants() -> dict[str, int]:
    digests = json.loads(
        Path("/tmp/gitferry-legacy-return-variant-digests.json").read_text(encoding="utf-8")
    )
    if set(digests) != {"stale", "wrong-installation"}:
        raise RuntimeError("legacy exceptions are limited to the two domain-negative fixtures")
    trust = TransportTrust(StateStore(DATABASE))
    for digest in digests.values():
        trust.approve_legacy(digest, "return")
    return {"approved": len(digests)}


def trust_return_signer() -> dict[str, str]:
    public = serialization.load_pem_public_key(
        Path("/tmp/package-admission-public-key.pem").read_bytes()
    )
    if not isinstance(public, Ed25519PublicKey):
        raise RuntimeError("return signer public key is invalid")
    identity = TransportTrust(StateStore(DATABASE)).trust_signer(public, "return")
    return {"status": "approved", "purpose": "return", "key_id": identity}


def _unreachable(host: str, port: int) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=2):
            return False
    except OSError:
        return True


def _api_application(state: StateStore):
    # Exercise the actual managed runtime, including its worker wiring. Keep
    # storage roots disjoint and references local to this source-only context.
    os.environ.update(
        {
            "GITFERRY_RUNTIME_MANAGED": "1",
            "GITFERRY_STATE_DB": str(DATABASE),
            "GITFERRY_PACKAGE_DIR": str(PACKAGE_DIR),
            "GITFERRY_WORK_DIR": str(WORK_DIR),
            "GITFERRY_SECRET_DIR": str(ROOT / "secrets"),
            "GITFERRY_CA_DIR": str(ROOT / "ca"),
            "GITFERRY_SIGNING_KEY_FILE": str(ROOT / "transport-signing-key.pem"),
        }
    )
    DATABASE.chmod(0o600)
    auth = AuthService(state)
    if not auth.bootstrap_completed():
        auth.bootstrap_admin("synthetic.admin", "synthetic integration passphrase")
    return create_app(auth_service=auth, session_cookie_secure=False)


def _api_login(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={
            "username": "synthetic.admin",
            "password": "synthetic integration passphrase",
        },
    )
    response.raise_for_status()
    csrf = client.cookies.get("gitferry_csrf")
    if not csrf:
        raise RuntimeError("API login did not issue a CSRF cookie")
    return {"x-gitferry-csrf": csrf}


def _download(client: TestClient, export_id: str, archive: Path) -> dict[str, str | int]:
    with client.stream("GET", f"/api/v1/exports/{export_id}/download") as response:
        response.raise_for_status()
        digest = hashlib.sha256()
        size = 0
        with archive.open("wb") as output:
            for chunk in response.iter_bytes():
                output.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        return {
            "archive_sha256": digest.hexdigest(),
            "archive_bytes": size,
            "header_sha256": response.headers["x-archive-sha256"],
            "header_bytes": int(response.headers["content-length"]),
        }


def capture() -> dict[str, Any]:
    shutil.rmtree(ROOT, ignore_errors=True)
    for directory in (DATABASE.parent, PACKAGE_DIR, WORK_DIR, ROOT / "secrets", ROOT / "ca"):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ensure_signing_key()
    token = _token()
    _setup_source_repository(token)
    label = _admin_request(
        token,
        "POST",
        f"/repos/{REPOSITORY}/labels",
        json={"name": "return-label", "color": "aabbcc", "description": "Original A label"},
    ).json()
    # Seed the selected source object before the read-only capture starts.  The
    # capture itself is then limited to GETs plus Git upload-pack POSTs.
    issue = _source_request(
        "POST",
        "/repos/" + REPOSITORY + "/issues",
        json={"title": "Source export issue", "body": "Synthetic source-only capture"},
    ).json()
    _admin_request(
        token,
        "PUT",
        f"/repos/{REPOSITORY}/issues/{issue['number']}/labels",
        json={"labels": [label["id"]]},
    )
    _source_request(
        "POST",
        f"/repos/{REPOSITORY}/issues/{issue['number']}/comments",
        username="comment-author",
        json={"body": "Synthetic source export comment"},
    )
    shutil.copyfile("/tmp/source-export-trusted.pem", ROOT / "trusted.pem")
    shutil.copyfile("/tmp/source-export-trusted.key", ROOT / "trusted.key")
    shutil.copyfile(ROOT / "trusted.pem", ROOT / "ca" / "source-ca.pem")
    (ROOT / "secrets" / "source-token").write_text(token, encoding="ascii")
    (ROOT / "secrets" / "source-token").chmod(0o600)
    state = StateStore(DATABASE)
    own_public = serialization.load_pem_public_key((ROOT / "transport-public-key.pem").read_bytes())
    if not isinstance(own_public, Ed25519PublicKey):
        raise RuntimeError("local signer public key is invalid")
    own_key_id = TransportTrust(state).trust_signer(own_public, "return")
    AuthService(state).bootstrap_admin("synthetic.admin", "synthetic integration passphrase")
    DATABASE.chmod(0o600)
    profiles = ProfileService(state)
    plan_worker.ROOT = ROOT
    plan_worker.URL = "http://source:3000"
    with plan_worker.proxy(preserve_origin=True):
        profiles.create(
            ConnectionProfile(
                SOURCE,
                "Synthetic source",
                plan_worker.HTTPS,
                "source-export-install",
                "source-token",
                "source-ca.pem",
            )
        )
        state.register_instance(
            RECIPIENT, "Synthetic target", "https://target.invalid", "target-export-install"
        )
        evidence = probe_connection(
            profiles,
            SOURCE,
            expected_revision=1,
            references=LocalReferences(ROOT / "secrets", ROOT / "ca"),
        )
        approve_connection(
            profiles, SOURCE, expected_revision=1, evidence_digest=evidence["evidence_digest"]
        )
        seed_native_browser(ROOT, token)
        _source_request(
            "POST",
            f"/repos/{REPOSITORY}/releases",
            username="comment-author",
            json={
                "tag_name": "return-release",
                "target_commitish": "main",
                "name": "Original release",
                "body": "Original A release",
                "draft": False,
                "prerelease": False,
            },
        )
        (ROOT / "remote-events.jsonl").unlink(missing_ok=True)
        return {"status": "prepared", "trusted_own_return_key_id": own_key_id}


def capture_result() -> dict[str, Any]:
    state = StateStore(DATABASE)
    service = SourceExports(
        state,
        RuntimePaths(DATABASE, PACKAGE_DIR, WORK_DIR),
        LocalReferences(ROOT / "secrets", ROOT / "ca"),
    )
    jobs = service.list()
    if len(jobs) != 1:
        raise RuntimeError("browser did not create exactly one source export")
    export_id = jobs[0]["export_id"]
    captured = service.get(export_id)
    (ROOT / "browser-export-id").write_text(export_id)
    artifact = inspect_package(PACKAGE_DIR / export_id)
    archive = ROOT / "source-export-browser.zip"
    if not archive.is_file():
        raise RuntimeError("browser archive was not copied into source container")
    browser_evidence = json.loads((ROOT / "browser-evidence.json").read_text())
    archive_info = {
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "archive_bytes": archive.stat().st_size,
        "header_sha256": browser_evidence.get("download_header_sha256", ""),
        "header_bytes": browser_evidence.get("download_header_bytes", 0),
    }
    manifest = artifact.directory / "metadata" / "manifest.json"
    events = [json.loads(line) for line in (ROOT / "remote-events.jsonl").read_text().splitlines()]
    return {
        "job": captured,
        "api_queue_status": browser_evidence["queue_status"],
        "api_queue_export_id": browser_evidence["export_id"],
        "api_delivery": SourceExportJobs(state, RuntimePaths(DATABASE, PACKAGE_DIR, WORK_DIR)).get(
            export_id
        ),
        "api_download": archive_info,
        "package_digest": artifact.digest_sha256,
        "archive_sha256": archive_info["archive_sha256"],
        "archive_bytes": archive_info["archive_bytes"],
        "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "proxy_calls": events,
        "remote_calls": _observed_source_requests(),
        "source_api_writes": [
            call
            for call in events
            if call["method"] in {"POST", "PUT", "PATCH", "DELETE"}
            and "/git-upload-pack" not in call["path"]
            and not (
                call["path"].endswith("/objects/batch") and call.get("lfs_operation") == "download"
            )
        ],
        "git_upload_pack_posts": [
            call
            for call in events
            if call["method"] == "POST" and call["path"].endswith("/git-upload-pack")
        ],
        "source_db": str(DATABASE),
        "source_db_sha256": hashlib.sha256(DATABASE.read_bytes()).hexdigest(),
        "source_exports_rows": len(service.list()),
        "source_target_unreachable": _unreachable("target", 3000),
        "source_external_unreachable": _unreachable("1.1.1.1", 80),
        "package": str(archive),
    }


def replay() -> dict[str, Any]:
    state = StateStore(DATABASE)
    service = _service()
    export_id = (ROOT / "browser-export-id").read_text().strip()
    before = service.get(export_id)
    events_before = (ROOT / "remote-events.jsonl").read_text(encoding="utf-8").splitlines()
    # Keep the original core replay proof, then repeat the browser command too.
    # The source TLS proxy is no longer running in this fresh process.
    captured_again = service.run(export_id)
    replay_archive = ROOT / "source-export-replay.zip"
    with TestClient(_api_application(state), base_url="http://testserver") as client:
        client.get("/readyz").raise_for_status()
        headers = _api_login(client)
        after = client.post(
            "/api/v1/exports",
            json={"export_id": export_id, "request": before["request"]},
            headers=headers,
        )
        after.raise_for_status()
        details = after.json()
        downloaded = _download(client, export_id, replay_archive)
    events_after = (ROOT / "remote-events.jsonl").read_text(encoding="utf-8").splitlines()
    return {
        "status": before["status"],
        "package_digest": before["package_digest"],
        "archive_sha256": downloaded["archive_sha256"],
        "api_status": details["status"],
        "no_source_access": events_before == events_after,
        "unchanged": before == captured_again == service.get(export_id),
    }


def serve_browser(
    *, interrupt_return_confirmation: bool = False, drift_state: bool = False
) -> None:
    database = DATABASE.with_name("git-return-drift.sqlite3") if drift_state else DATABASE
    if drift_state and not database.is_file():
        raise RuntimeError("local drift evidence has not been recorded")
    os.environ.update(
        {
            "GITFERRY_RUNTIME_MANAGED": "1",
            "GITFERRY_STATE_DB": str(database),
            "GITFERRY_PACKAGE_DIR": str(PACKAGE_DIR),
            "GITFERRY_WORK_DIR": str(WORK_DIR),
            "GITFERRY_SECRET_DIR": str(ROOT / "secrets"),
            "GITFERRY_CA_DIR": str(ROOT / "ca"),
            "GITFERRY_SIGNING_KEY_FILE": str(ROOT / "transport-signing-key.pem"),
        }
    )
    plan_worker.ROOT, plan_worker.URL = ROOT, "http://source:3000"
    with plan_worker.proxy(preserve_origin=True, record_reads=True):
        if not interrupt_return_confirmation:
            serve(ROOT)
            return
        confirm = StateStore.confirm_operation

        def interrupt(
            state: StateStore,
            operation_id: str,
            target: TargetConfirmation,
            before_commit: Any = None,
        ) -> OperationRecord:
            operation = state.get_operation(operation_id)
            if (
                operation.operation_type != "create_issue"
                or operation.target_repository_scope != REPOSITORY
            ):
                return confirm(state, operation_id, target, before_commit)

            def rollback() -> None:
                raise OperationBlocked("synthetic stop before the local confirmation commit")

            try:
                return confirm(state, operation_id, target, rollback)
            except OperationBlocked:
                state.mark_outcome_unknown(operation_id, "synthetic local confirmation interrupted")
                raise

        with patch.object(StateStore, "confirm_operation", interrupt):
            serve(ROOT)


def start_browser(
    *,
    interrupt_return_confirmation: bool = False,
    drift_state: bool = False,
    cancel_phase: str | None = None,
    crash_phase: str | None = None,
) -> dict[str, Any]:
    mode = "serve-browser"
    command = [sys.executable, __file__, mode]
    if interrupt_return_confirmation:
        command.append("--interrupt-return-confirmation")
    if drift_state:
        command.append("--drift-state")
    if cancel_phase:
        command.extend(["--cancel-phase", cancel_phase])
    if crash_phase:
        command.extend(["--crash-phase", crash_phase])
    pid_path = ROOT / "browser-server.pid"
    if pid_path.exists():
        raise RuntimeError("source browser server already has a registered process")
    with (ROOT / "browser-server.log").open("ab") as log:
        process = subprocess.Popen(  # noqa: S603 -- fixed worker entrypoint
            command,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    pid_path.write_text(str(process.pid))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("source browser server stopped before readiness")
        try:
            if (
                httpx.get("http://localhost:8080/healthz", timeout=1, trust_env=False).status_code
                == 200
            ):
                return {"status": "ready", "pid": process.pid}
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError("source browser server readiness timed out")


def stop_browser() -> dict[str, Any]:
    pid_path = ROOT / "browser-server.pid"
    try:
        pid = int(pid_path.read_text())
    except FileNotFoundError:
        return {"status": "stopped"}
    command = Path(f"/proc/{pid}/cmdline").read_bytes()
    if b"source_export_worker.py" not in command or b"serve-browser" not in command:
        raise RuntimeError("source browser process identity changed")
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        status = Path(f"/proc/{pid}/stat")
        if process_exited(status):
            pid_path.unlink()
            return {"status": "stopped"}
        time.sleep(0.1)
    raise RuntimeError("source browser server did not stop")


def crash_browser() -> dict[str, Any]:
    pid_path = ROOT / "browser-server.pid"
    pid = int(pid_path.read_text())
    command = Path(f"/proc/{pid}/cmdline").read_bytes()
    if b"source_export_worker.py" not in command or b"serve-browser" not in command:
        raise RuntimeError("source browser process identity changed")
    os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process_exited(Path(f"/proc/{pid}/stat")):
            pid_path.unlink()
            return {"status": "killed", "pid": pid}
        time.sleep(0.1)
    raise RuntimeError("source browser server did not exit after SIGKILL")


def inventory_events(identifier: str) -> dict[str, Any]:
    state = StateStore(DATABASE)
    return InventoryJobs(state).get(identifier)


def serve_cancel_browser(phase: str) -> None:
    if phase == "inventory":
        observe = InventoryJobs._observe

        def pause_inventory(jobs, job):
            document = observe(jobs, job)
            identifier = job["inventory_id"]
            wait_for_cancellation(
                ROOT,
                phase,
                {"id": identifier, "observed_repositories": len(document.repositories)},
                lambda: jobs.get(identifier)["cancel_requested"],
            )
            return document

        with patch.object(InventoryJobs, "_observe", pause_inventory):
            serve_browser()
        return

    check = SourceExportJobs._check_archive_capacity

    def pause_archive(jobs, directory, artifact, *, signing):
        check(jobs, directory, artifact, signing=signing)
        identifier = directory.name
        wait_for_cancellation(
            ROOT,
            phase,
            {"id": identifier, "package_digest": artifact.digest_sha256},
            lambda: jobs.get(identifier)["cancel_requested"],
        )

    with patch.object(SourceExportJobs, "_check_archive_capacity", pause_archive):
        serve_browser()


def serve_crash_browser(phase: str) -> None:
    if phase == "inventory":
        observe = InventoryJobs._observe

        def pause_inventory(jobs, job):
            document = observe(jobs, job)
            hold_at_interruption_boundary(
                ROOT,
                f"{phase}-crash",
                {"id": job["inventory_id"], "observed_repositories": len(document.repositories)},
            )
            return document

        with patch.object(InventoryJobs, "_observe", pause_inventory):
            serve_browser()
        return

    run_next = SourceExportJobs.run_next

    def publish_then_pause(jobs, *, after_publish_hook=None):
        def hook():
            if after_publish_hook is not None:
                after_publish_hook()
            identifier = jobs.list()[0]["export_id"]
            delivery = jobs.get(identifier)
            archive = jobs._directory(identifier, create=False) / "package.zip"
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            hold_at_interruption_boundary(
                ROOT,
                "export-crash",
                {
                    "id": identifier,
                    "package_digest": delivery["package_digest"],
                    "archive_sha256": digest,
                },
            )

        return run_next(jobs, after_publish_hook=hook)

    with patch.object(SourceExportJobs, "run_next", publish_then_pause):
        serve_browser()


def _observed_source_requests() -> int:
    return len((ROOT / "remote-request-count.log").read_text().splitlines())


def stopped_export_evidence() -> dict[str, Any]:
    boundary = json.loads((ROOT / "export-boundary.json").read_text())
    paths = RuntimePaths(DATABASE, PACKAGE_DIR, WORK_DIR)
    job = SourceExportJobs(StateStore(DATABASE), paths).get(boundary["id"])
    return {
        "id": boundary["id"],
        "status": job["status"],
        "capture_status": job["capture_status"],
        "archive_sha256": job["archive_sha256"],
        "package_digest": boundary["package_digest"],
        "remote_calls": _observed_source_requests(),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    actions = {
        "capture": capture_result,
        "prepare-browser": capture,
        "trust-return-signer": trust_return_signer,
        "approve-legacy-return-variants": approve_legacy_return_variants,
        "replay": replay,
        "start-browser": start_browser,
        "start-browser-inventory-cancel": lambda: start_browser(cancel_phase="inventory"),
        "start-browser-export-cancel": lambda: start_browser(cancel_phase="export"),
        "start-browser-inventory-crash": lambda: start_browser(crash_phase="inventory"),
        "start-browser-export-crash": lambda: start_browser(crash_phase="export"),
        "inventory-crash-boundary": lambda: read_cancellation_boundary(ROOT, "inventory-crash"),
        "export-crash-boundary": lambda: read_cancellation_boundary(ROOT, "export-crash"),
        "crash-browser": crash_browser,
        "inventory-events": None,
        "inventory-boundary": lambda: read_cancellation_boundary(ROOT, "inventory"),
        "export-boundary": lambda: read_cancellation_boundary(ROOT, "export"),
        "stopped-export": stopped_export_evidence,
        "start-browser-return-fault": lambda: start_browser(interrupt_return_confirmation=True),
        "start-browser-drift": lambda: start_browser(drift_state=True),
        "stop-browser": stop_browser,
    }
    parser.add_argument("mode", choices=(*actions, "serve-browser"))
    parser.add_argument("--interrupt-return-confirmation", action="store_true")
    parser.add_argument("--drift-state", action="store_true")
    parser.add_argument("--cancel-phase", choices=("inventory", "export"))
    parser.add_argument("--crash-phase", choices=("inventory", "export"))
    parser.add_argument("--id")
    args = parser.parse_args()
    if args.mode == "serve-browser":
        _ensure_signing_key()
        if args.cancel_phase:
            serve_cancel_browser(args.cancel_phase)
            return
        if args.crash_phase:
            serve_crash_browser(args.crash_phase)
            return
        serve_browser(
            interrupt_return_confirmation=args.interrupt_return_confirmation,
            drift_state=args.drift_state,
        )
        return
    try:
        if args.mode == "inventory-events":
            if not args.id:
                raise RuntimeError("inventory id is required")
            result = inventory_events(args.id)
        else:
            result = actions[args.mode]()
        print(json.dumps(result, sort_keys=True))
    except Exception as error:
        # Retain useful code locations without exception messages, request data,
        # credentials or private runtime paths in publishable diagnostics.
        evidence = {
            "mode": args.mode,
            "exception_type": type(error).__name__,
            "frames": [
                {"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
                for frame in traceback.extract_tb(error.__traceback__)
            ],
        }
        print("GITFERRY_PROBE_ERROR " + json.dumps(evidence), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
