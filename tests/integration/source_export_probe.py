"""Bounded real source-export capture and offline replay evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from browser_tunnel import browser_tunnel
from connection_profile_probe import certificate
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from gitea_compat import PRIMARY_GITEA_VERSION
from gitferry.application_package import PackageError, inspect_package
from gitferry.package_archive import receive_package_archive
from gitferry.package_trust import archive_policy, record_archive_evidence
from gitferry.state_store import StateStore
from gitferry.transport_trust import TransportTrust, public_key_id
from support import (
    ADMIN,
    COMPOSE,
    PACKAGE,
    SOURCE_URL,
    WORK,
    ProbeFailure,
    api,
    docker_copy,
    docker_service_exec,
    flush_fixture_queues,
    run,
)

REPOSITORY = "source-export-lab/selected"


ASSERTIONS = frozenset(
    {
        "source_capture_confirmed",
        "actual_git_bundle_captured",
        "organization_and_team_captured",
        "issue_comment_distinct_author_claims",
        "manifest_v2_unchanged",
        "byte_archive_exact",
        "source_context_cannot_target_or_external",
        "capture_has_no_api_writes",
        "offline_replay_exact",
        "target_only_archive_verified",
        "signed_archive_trust_a_to_b",
        "signed_archive_trust_b_to_a",
        "signed_archive_rejections_before_domain_facts",
        "source_and_target_databases_independent",
        "package_admission_apply_confirmed",
        "structure_phase_confirmed_without_bindings_or_memberships",
        "late_full_plan_reused_structure_operations",
        "native_authors_parent_and_git_refs",
        "target_only_archive_and_external_unreachable",
        "package_admission_database_independent",
        "no_user_preparation_blocks_metadata",
        "package_replay_process_restart_no_extra_posts_or_objects",
        "api_queue_background_download",
        "api_restart_replay_no_source_access",
        "target_upload_files_only_before_local_setup",
        "target_upload_replay_persistent_identity",
        "inventory_cancel_restart_same_selection",
        "export_cancel_restart_confirmed_capture_reused",
        "export_process_crash_restart_same_capture_archive",
        "inventory_process_crash_restart_same_selection",
        "upload_cancel_restart_same_archive_no_admission",
        "intake_process_crash_restart_same_archive_no_duplicate_admission",
        "guided_browser_first_import",
        "guided_browser_source_export",
        "guided_browser_inventory_bound_export",
        "guided_browser_target_collision",
        "guided_browser_preview_no_remote_write",
        "guided_browser_production_runtime",
        "guided_selected_set_and_control",
        "guided_browser_restart_read_only",
        "directory_equal_login_realms_explicit_bindings",
        "directory_claim_drift_restart_blocked",
        "directory_ad_identity_drift_restart_blocked",
        "directory_outage_blocks_without_rebinding",
        "directory_group_drift_requires_review",
        "directory_conflict_desktop_recovery",
        "directory_recovery_no_transfer_writes",
        "directory_ldap_reader_clone_allowed",
        "directory_ldap_reader_push_denied",
        "directory_ldap_writer_clone_allowed",
        "directory_ldap_writer_push_allowed",
        "directory_ldap_outsider_denied",
        "directory_functional_users_non_admin",
        "directory_owners_isolated",
        "directory_intended_team_members",
        "directory_selected_repository_relations",
        "directory_reader_unit_permissions",
        "directory_writer_unit_permissions",
        "structure_account_counts_unchanged",
        "git_return_file_only",
        "git_return_ref_object_exact",
        "git_return_existing_branch_fast_forward",
        "git_return_clone_reachable_object",
        "git_return_selected_drift_blocks_before_push",
        "git_return_live_writer_after_preflight",
        "git_return_protected_ref_blocks_before_push",
        "git_return_lost_response_requires_exact_recovery",
        "git_return_replay_restart_no_duplicate",
        "git_return_control_and_network_isolation",
        "git_joint_return_v6_file_only",
        "git_joint_return_desktop_unknown_resolution",
        "git_joint_reconciliation_timestamp_persisted",
        "git_joint_return_desktop_package_rejections",
        "git_joint_return_metadata_identity_and_parent",
        "git_joint_return_git_ref_and_control",
        "git_joint_return_replay_no_duplicate",
        "git_joint_return_label_definitions",
        "git_joint_return_issue_label_origins",
        "git_joint_return_release_origins",
        "git_joint_return_asset_parents_and_bytes",
    }
)

TARGET_REPLAY_PROGRAM = """from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from cryptography.hazmat.primitives import serialization
from gitferry.package_archive import receive_package_archive
from gitferry.package_trust import archive_policy, record_archive_evidence
from gitferry.state_store import StateStore
from gitferry.transport_trust import TransportTrust
try:
    urllib.request.urlopen('http://source:3000/api/v1/version', timeout=2)
except urllib.error.URLError:
    pass
else:
    raise RuntimeError('source reachable from target context')
db = Path('/state/source-export-target.sqlite3')
state = StateStore(db)
public = serialization.load_pem_public_key(Path('/tmp/source-export-public-key.pem').read_bytes())
trust = TransportTrust(state)
trust.trust_signer(public, 'provision')
archive_key_id = None
def record(artifact, evidence):
    global archive_key_id
    archive_key_id = evidence.key_id
    with state.transaction() as connection:
        record_archive_evidence(connection, 'source-export-target', artifact, evidence)
received = receive_package_archive(
    Path('/package/source-export-real.zip'), Path('/state/source-export-target'),
    policy=archive_policy(state), before_trusted_publish=record,
)
with state.read_connection() as connection:
    source_exports_rows = connection.execute('SELECT count(*) FROM source_exports').fetchone()[0]
    signed_evidence = connection.execute(
        'SELECT purpose, archive_sha256 FROM transport_archive_evidence '
        'WHERE package_ref=?', ('source-export-target',)
    ).fetchone()
print(json.dumps({
    'target_db_sha256': hashlib.sha256(db.read_bytes()).hexdigest(),
    'source_exports_rows': source_exports_rows,
    'source_state_absent': not Path('/state/source-export').exists(),
    'signed_archive': bool(signed_evidence and signed_evidence['purpose'] == 'provision'),
    'archive_sha256': signed_evidence['archive_sha256'] if signed_evidence else None,
    'key_id': archive_key_id,
}))
"""
compile(TARGET_REPLAY_PROGRAM, "<target-replay>", "exec")


def _worker(mode: str, *arguments: str) -> dict[str, Any]:
    result = docker_service_exec(
        "gitferry-a",
        ["python", "/probe/source_export_worker.py", mode, *arguments],
        timeout=240,
        check=False,
    )
    if result.returncode:
        diagnostic = docker_service_exec(
            "gitferry-a", ["cat", "/state/source-export/browser-server.log"], check=False
        )
        if diagnostic.returncode == 0:
            (WORK / "source-browser-server.log").write_text(diagnostic.stdout)
        evidence = {"mode": mode, "exit_code": result.returncode}
        for line in result.stderr.splitlines():
            if line.startswith("GITFERRY_PROBE_ERROR "):
                evidence.update(json.loads(line.removeprefix("GITFERRY_PROBE_ERROR ")))
        (WORK / "source-export-worker-failure.json").write_text(json.dumps(evidence, indent=2))
        raise ProbeFailure(
            f"source export worker {mode} failed; see source-export-worker-failure.json"
        )
    return json.loads(result.stdout)


def _target_worker(mode: str, context: str = "normal", *arguments: str) -> dict[str, Any]:
    result = docker_service_exec(
        "gitferry-b",
        ["python", "/probe/package_admission_worker.py", mode, "--context", context, *arguments],
        timeout=240,
        check=False,
    )
    if result.returncode:
        evidence = {"mode": mode, "context": context, "exit_code": result.returncode}
        for line in result.stderr.splitlines():
            if line.startswith("GITFERRY_PROBE_ERROR "):
                evidence.update(json.loads(line.removeprefix("GITFERRY_PROBE_ERROR ")))
        (WORK / "target-browser-worker-failure.json").write_text(json.dumps(evidence, indent=2))
        raise ProbeFailure(f"package admission worker {mode} failed with exit {result.returncode}")
    return json.loads(result.stdout)


def _git_return_worker(
    service: str,
    mode: str,
    *,
    expected_exit_code: int | None = None,
) -> dict[str, Any]:
    result = docker_service_exec(
        service, ["python", "/probe/git_return_worker.py", mode], timeout=240, check=False
    )
    if expected_exit_code is not None and result.returncode == expected_exit_code:
        return {
            "status": "expected_crash",
            "returncode": result.returncode,
            "stderr": result.stderr[-2000:],
        }
    if result.returncode:
        evidence = {"service": service, "mode": mode, "exit_code": result.returncode}
        for line in result.stderr.splitlines():
            if line.startswith("GITFERRY_PROBE_ERROR "):
                evidence.update(json.loads(line.removeprefix("GITFERRY_PROBE_ERROR ")))
        (WORK / "git-return-worker-failure.json").write_text(json.dumps(evidence, indent=2))
        raise ProbeFailure(f"Git return worker {service}/{mode} failed")
    if expected_exit_code is not None:
        raise ProbeFailure(
            f"Git return worker {service}/{mode} returned normally; "
            f"expected exit {expected_exit_code}"
        )
    return json.loads(result.stdout)


def _run_browser(
    archive: Path,
    phase: str,
    base_url: str,
    *,
    evidence_name: str | None = None,
    operator_evidence: Path | None = None,
    extra_environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    evidence_name = evidence_name or phase
    evidence = WORK / f"browser-{evidence_name}.json"
    environment = {
        **os.environ,
        "GITFERRY_INTEGRATION_ARCHIVE": str(archive),
        "GITFERRY_INTEGRATION_EVIDENCE": str(evidence),
        "GITFERRY_INTEGRATION_APP_URL": base_url,
        "GITFERRY_INTEGRATION_BROWSER_OUTPUT": str(WORK / ("browser-" + evidence_name)),
        "GITFERRY_INTEGRATION_SOURCE_DOWNLOAD": str(archive),
        "GITFERRY_INTEGRATION_OPERATOR_EVIDENCE": str(operator_evidence or ""),
        **(extra_environment or {}),
    }
    with (WORK / f"browser-{evidence_name}.log").open("wb") as log:
        result = subprocess.run(  # noqa: S603
            [
                shutil.which("npx") or "/usr/bin/npx",
                "playwright",
                "test",
                "--config=playwright.integration.config.ts",
                "--grep",
                phase,
            ],
            cwd=Path(__file__).parents[2] / "frontend",
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=180,
        )
    if result.returncode or not evidence.is_file():
        raise ProbeFailure("real first-import browser phase failed: " + phase)
    value = json.loads(evidence.read_text())
    if value.get("status") != "passed":
        raise ProbeFailure("missing first-import browser evidence: " + phase)
    return value


def _receive_signed_archive(
    archive: Path,
    destination: Path,
    public_key_path: Path,
    package_ref: str,
    *,
    purpose: str = "provision",
):
    state = StateStore(WORK / f"archive-evidence-{package_ref}.sqlite3")
    public_key = serialization.load_pem_public_key(public_key_path.read_bytes())
    if not isinstance(public_key, Ed25519PublicKey):
        raise ProbeFailure("integration archive signer is not an Ed25519 key")
    key_id = TransportTrust(state).trust_signer(public_key, purpose)
    evidence: dict[str, Any] = {}

    def persist(artifact: Any, archive_evidence: Any) -> None:
        evidence.update(
            key_id=archive_evidence.key_id,
            purpose=archive_evidence.purpose,
            archive_sha256=archive_evidence.archive_sha256,
        )
        with state.transaction() as connection:
            record_archive_evidence(connection, package_ref, artifact, archive_evidence)

    artifact = receive_package_archive(
        archive,
        destination,
        policy=archive_policy(state),
        before_trusted_publish=persist,
    )
    if evidence.get("key_id") != key_id or evidence.get("purpose") != purpose:
        raise ProbeFailure("host did not persist verified signed archive evidence")
    with state.read_connection() as connection:
        row = connection.execute(
            "SELECT package_digest, archive_sha256, purpose, envelope, signature "
            "FROM transport_archive_evidence WHERE package_ref=?",
            (package_ref,),
        ).fetchone()
    if row is None or row["envelope"] is None or row["signature"] is None:
        raise ProbeFailure("host archive evidence is not durably signed")
    return artifact, {**evidence, "package_digest": row["package_digest"]}


def _reject_signed_archive(
    archive: Path,
    destination: Path,
    public_key_path: Path,
    package_ref: str,
    *,
    trust_purpose: str | None,
) -> bool:
    state = StateStore(WORK / f"archive-rejection-{package_ref}.sqlite3")
    if trust_purpose is not None:
        public_key = serialization.load_pem_public_key(public_key_path.read_bytes())
        if not isinstance(public_key, Ed25519PublicKey):
            raise ProbeFailure("integration archive signer is not an Ed25519 key")
        TransportTrust(state).trust_signer(public_key, trust_purpose)
    try:
        receive_package_archive(archive, destination, policy=archive_policy(state))
    except PackageError:
        rejected = True
    else:
        rejected = False
    with state.read_connection() as connection:
        evidence_rows = connection.execute(
            "SELECT count(*) FROM transport_archive_evidence"
        ).fetchone()[0]
        package_rows = connection.execute("SELECT count(*) FROM package_receipts").fetchone()[0]
    return rejected and not destination.exists() and evidence_rows == 0 and package_rows == 0


def _tamper_archive(source: Path, destination: Path) -> None:
    with ZipFile(source) as original, ZipFile(destination, "w") as changed:
        controls = {"envelope.json", "envelope.ed25519"}
        payload_name = next(name for name in original.namelist() if name not in controls)
        for name in original.namelist():
            content = original.read(name)
            if name == payload_name:
                content += b"tampered"
            changed.writestr(name, content)


def _return_archive_variants(archive: Path) -> dict[str, Path]:
    variants = {
        name: PACKAGE / f"joint-return-{name}.zip"
        for name in ("corrupt", "stale", "wrong-installation")
    }

    def descriptor(document: dict[str, Any], name: str, sidecar: str) -> dict[str, bytes]:
        data = (json.dumps(document, sort_keys=True) + "\n").encode()
        return {name: data, sidecar: (hashlib.sha256(data).hexdigest() + "\n").encode()}

    with ZipFile(archive) as original:
        document = json.loads(original.read("package.json"))
        repository = document["repositories"][0]
        refs = repository["comparison"]
        old_main = refs["original_baseline"]["refs/heads/main"]
        desired_main = refs["desired"]["refs/heads/main"]
        if old_main == desired_main:
            raise ProbeFailure("return fixture must contain a distinct main commit")
        # A structurally intact archive claims a later commit as the original baseline.
        refs["original_baseline"]["refs/heads/main"] = desired_main
        document["package_id"] += "-stale"
        stale = descriptor(document, "package.json", "package.sha256")

        # The same registration key can designate a replacement installation.
        document = json.loads(original.read("package.json"))
        manifest_path = "metadata/manifest.json"
        manifest = json.loads(original.read(manifest_path))
        for data in (document, manifest):
            data["recipient"]["installation_marker"] += "-replaced"
        document["package_id"] += "-replacement"
        metadata = descriptor(manifest, manifest_path, manifest_path + ".sha256")
        document["metadata"]["digest_sha256"] = hashlib.sha256(metadata[manifest_path]).hexdigest()

        replacements = {
            "stale": stale,
            "wrong-installation": {
                **metadata,
                **descriptor(document, "package.json", "package.sha256"),
            },
        }
        variants["corrupt"].write_bytes(b"invalid GitFerry ZIP fixture")
        for case, path in variants.items():
            if case == "corrupt":
                continue
            with ZipFile(path, "w") as variant:
                replacements_for_case = replacements[case]
                for name in original.namelist():
                    if name in {"envelope.json", "envelope.ed25519"}:
                        continue
                    content = (
                        replacements_for_case[name]
                        if name in replacements_for_case
                        else original.read(name)
                    )
                    variant.writestr(name, content)
    return variants


def _check_desktop_rejection(case: str, archive: Path, url: str, *, side: str) -> dict[str, Any]:
    service = f"gitferry-{side}"
    action = f"admission-snapshot-{side}"
    before = _git_return_worker(service, action)
    evidence = _run_browser(archive, f"return-reject-{case}", url)
    after = _git_return_worker(service, action)
    return {
        **evidence,
        "context": side,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "facts_unchanged": before["facts"] == after["facts"],
        "no_remote_writes": before["remote_calls"] == after["remote_calls"],
    }


def run_source_export_probe() -> dict[str, Any]:
    worker_path = Path(__file__).with_name("source_export_worker.py")
    docker_copy(worker_path, "gitferry-a:/probe/source_export_worker.py")
    for service in ("gitferry-a", "gitferry-b"):
        docker_copy(
            worker_path.with_name("git_return_worker.py"),
            f"{service}:/probe/git_return_worker.py",
        )
        docker_copy(
            worker_path.with_name("native_browser_fixture.py"),
            f"{service}:/probe/native_browser_fixture.py",
        )
        docker_copy(
            worker_path.with_name("browser_runtime.py"), f"{service}:/probe/browser_runtime.py"
        )
    docker_copy(worker_path.with_name("plan_worker.py"), "gitferry-a:/probe/plan_worker.py")
    docker_copy(
        worker_path.with_name("package_admission_worker.py"),
        "gitferry-b:/probe/package_admission_worker.py",
    )
    tls_directory = WORK / "source-export-tls"
    tls_directory.mkdir()
    cert, key = certificate(tls_directory, "trusted")
    docker_copy(cert, "gitferry-a:/tmp/source-export-trusted.pem")
    docker_copy(key, "gitferry-a:/tmp/source-export-trusted.key")
    docker_copy(cert, "gitferry-b:/tmp/package-admission-trusted.pem")
    docker_copy(key, "gitferry-b:/tmp/package-admission-trusted.key")
    token = api(
        SOURCE_URL,
        "POST",
        "/users/gitferry-admin/tokens",
        auth=ADMIN,
        json_body={"name": "source-export-probe", "scopes": ["all"]},
    )["sha1"]
    token_path = WORK / ".source-export-token"
    token_path.write_text(token, encoding="ascii")
    token_path.chmod(0o600)
    try:
        docker_copy(token_path, "gitferry-a:/tmp/source-export-admin-token")
    finally:
        token_path.unlink()
    _worker("prepare-browser")
    source_public_key = WORK / "source-export-public-key.pem"
    docker_copy("gitferry-a:/state/source-export/transport-public-key.pem", source_public_key)
    docker_copy(source_public_key, "gitferry-b:/tmp/source-export-public-key.pem")
    archive_host = PACKAGE / "source-export-real.zip"
    inventory_process = _worker("start-browser-inventory-cancel")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            inventory_queued = _run_browser(archive_host, "cancel-inventory-start", base_url)
            inventory_boundary = _worker("inventory-boundary")
            inventory_cancelled = _run_browser(archive_host, "cancel-inventory-apply", base_url)
    finally:
        _worker("stop-browser")
    export_process = _worker("start-browser-export-cancel")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            export_queued = _run_browser(archive_host, "cancel-export-start", base_url)
            _worker("export-boundary")
            export_cancelled = _run_browser(archive_host, "cancel-export-apply", base_url)
    finally:
        _worker("stop-browser")
    stopped_export = _worker("stopped-export")
    export_crash_process = _worker("start-browser-export-crash")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            export_crash_queued = _run_browser(archive_host, "crash-export-start", base_url)
            export_crash_boundary = _worker("export-crash-boundary")
            killed_export = _worker("crash-browser")
    finally:
        _worker("stop-browser")
    export_recovery_process = _worker("start-browser")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            export_crash_recovery = _run_browser(
                archive_host,
                "crash-export-recover",
                base_url,
                extra_environment={
                    "GITFERRY_INTEGRATION_EXPORT_ID": export_crash_queued["export_id"]
                },
            )
    finally:
        _worker("stop-browser")
    download_process = _worker("start-browser")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            source_browser = _run_browser(archive_host, "phase0", base_url)
    finally:
        _worker("stop-browser")
    if not archive_host.is_file() or archive_host.stat().st_size == 0:
        raise ProbeFailure("source browser did not download an archive")
    docker_copy(archive_host, "gitferry-a:/state/source-export/source-export-browser.zip")
    docker_copy(
        WORK / "browser-phase0.json", "gitferry-a:/state/source-export/browser-evidence.json"
    )
    captured = _worker("capture")
    replay = _worker("replay")
    cooperative_inventory_history = _worker(
        "inventory-events", "--id", inventory_queued["inventory_id"]
    )
    inventory_crash_process = _worker("start-browser-inventory-crash")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            inventory_crash_queued = _run_browser(archive_host, "crash-inventory-start", base_url)
            inventory_crash_boundary = _worker("inventory-crash-boundary")
            killed_inventory = _worker("crash-browser")
    finally:
        _worker("stop-browser")
    inventory_recovery_process = _worker("start-browser")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            inventory_crash_recovery = _run_browser(
                archive_host,
                "crash-inventory-recover",
                base_url,
                extra_environment={
                    "GITFERRY_INTEGRATION_INVENTORY_ID": inventory_crash_queued["inventory_id"]
                },
            )
    finally:
        _worker("stop-browser")
    inventory_crash_history = _worker(
        "inventory-events", "--id", inventory_crash_queued["inventory_id"]
    )
    archive_digest = hashlib.sha256(archive_host.read_bytes()).hexdigest()
    extracted = WORK / "source-export-target-receive"
    if extracted.exists():
        raise ProbeFailure("target receive destination unexpectedly exists")
    received, host_archive_evidence = _receive_signed_archive(
        archive_host, extracted, source_public_key, "host-source-export"
    )
    tampered_archive = PACKAGE / "source-export-tampered.zip"
    _tamper_archive(archive_host, tampered_archive)
    tampered_rejected = _reject_signed_archive(
        tampered_archive,
        WORK / "tampered-archive-receive",
        source_public_key,
        "tampered-archive",
        trust_purpose="provision",
    )
    unapproved_rejected = _reject_signed_archive(
        archive_host,
        WORK / "unapproved-archive-receive",
        source_public_key,
        "unapproved-archive",
        trust_purpose=None,
    )
    wrong_purpose_rejected = _reject_signed_archive(
        archive_host,
        WORK / "wrong-purpose-archive-receive",
        source_public_key,
        "wrong-purpose-archive",
        trust_purpose="return",
    )
    package = inspect_package(received.directory)
    manifest = received.directory / "metadata" / "manifest.json"
    target_probe = docker_service_exec(
        "gitferry-b",
        [
            "python",
            "-c",
            TARGET_REPLAY_PROGRAM,
        ],
        check=False,
    )
    api_writes = captured["source_api_writes"]
    if target_probe.returncode:
        raise ProbeFailure("target-only archive verification failed")
    target_details = json.loads(target_probe.stdout)
    setup = _target_worker("prepare-browser")
    managed_archive_rejections = _target_worker("managed-rejections")
    if (
        any(setup["counts"].values())
        or not setup["target_only"]
        or not setup["external_unreachable"]
    ):
        raise ProbeFailure(
            "browser setup contains unauthorized application facts or network access"
        )
    target_public_key = WORK / "package-admission-public-key.pem"
    docker_copy("gitferry-b:/state/package-admission/transport-public-key.pem", target_public_key)
    docker_copy(target_public_key, "gitferry-a:/tmp/package-admission-public-key.pem")
    _worker("trust-return-signer")
    _target_worker("trust-own-return-signer")
    stopped_upload_process = _target_worker("start-browser-upload-cancel")
    try:
        with browser_tunnel(COMPOSE) as base_url:
            upload_cancelled = _run_browser(archive_host, "cancel-upload", base_url)
    finally:
        _target_worker("stop-browser")
    stopped_upload = _target_worker("stopped-upload")
    resumed_upload_process = _target_worker("start-browser-upload-crash")
    try:
        with browser_tunnel(COMPOSE) as base_url:
            upload_crash_start = _run_browser(archive_host, "crash-upload-start", base_url)
            upload_crash_boundary = _target_worker("upload-crash-boundary")
            killed_upload = _target_worker("crash-browser")
    finally:
        _target_worker("stop-browser")
    upload_recovery_process = _target_worker("start-browser")
    try:
        with browser_tunnel(COMPOSE) as base_url:
            uploaded = _run_browser(
                archive_host,
                "crash-upload-recover",
                base_url,
                extra_environment={
                    "GITFERRY_INTEGRATION_UPLOAD_ID": upload_crash_start["upload_id"]
                },
            )
            _target_worker("browser-upload")
            _run_browser(archive_host, "structure", base_url)
            structure = _target_worker("browser-structure-result")
            _target_worker("browser-preview-snapshot")
            review_browser = _run_browser(archive_host, "phase2", base_url)
            preview = _target_worker("browser-preview")
            browser = _run_browser(archive_host, "phase5", base_url)
        docker_copy(
            WORK / "browser-phase2.json",
            "gitferry-b:/state/package-admission/browser-evidence.json",
        )
        target_package = _target_worker("browser-result")
    finally:
        try:
            docker_copy(
                "gitferry-b:/state/package-admission/browser-server.log",
                WORK / "browser-server.log",
            )
        finally:
            _target_worker("stop-browser")
    _target_worker("start-browser")
    try:
        with browser_tunnel(COMPOSE) as base_url:
            restart = _run_browser(archive_host, "phase3", base_url)
    finally:
        try:
            docker_copy(
                "gitferry-b:/state/package-admission/browser-server.log",
                WORK / "browser-server.log",
            )
        finally:
            _target_worker("stop-browser")
    target_replay = _target_worker("replay")
    upload_crash_history = _target_worker(
        "upload-events", "normal", "--id", upload_crash_start["upload_id"]
    )
    return_export = _git_return_worker("gitferry-b", "export-b")
    return_archive = PACKAGE / "git-return-real.zip"
    docker_copy("gitferry-b:/state/package-admission/git-return-real.zip", return_archive)
    docker_copy(return_archive, "gitferry-a:/state/source-export/git-return-real.zip")
    _, return_archive_evidence = _receive_signed_archive(
        return_archive,
        WORK / "host-return-archive-inspection",
        target_public_key,
        "host-return-export",
        purpose="return",
    )
    return_drift = _git_return_worker("gitferry-a", "drift-a")
    return_live_writer = _git_return_worker("gitferry-a", "live-writer-a")
    drift_evidence = WORK / "return-drift-operator.json"
    drift_evidence.write_text(json.dumps(return_drift), encoding="utf-8")
    drift_snapshot = _git_return_worker("gitferry-a", "admission-snapshot-a")
    _worker("start-browser-drift")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            desktop_drift = _run_browser(
                return_archive, "return-drift", base_url, operator_evidence=drift_evidence
            )
    finally:
        _worker("stop-browser")
    desktop_drift["no_remote_writes"] = (
        drift_snapshot["remote_calls"]
        == _git_return_worker("gitferry-a", "admission-snapshot-a")["remote_calls"]
    )
    return_protected = _git_return_worker("gitferry-a", "protected-a")
    return_crash = _git_return_worker("gitferry-a", "crash-a", expected_exit_code=42)
    return_recovery = _git_return_worker("gitferry-a", "recover-a")
    return_replay = _git_return_worker("gitferry-a", "replay-a")
    joint_source = _git_return_worker("gitferry-b", "prepare-joint-b")
    joint_archive = PACKAGE / "joint-return-real.zip"
    _target_worker("start-browser")
    try:
        with browser_tunnel(COMPOSE) as base_url:
            joint_export = _run_browser(joint_archive, "return-export", base_url)
            wrong_recipient = _check_desktop_rejection(
                "wrong-recipient", joint_archive, base_url, side="b"
            )
    finally:
        _target_worker("stop-browser")
    digest = hashlib.sha256(joint_archive.read_bytes()).hexdigest()
    if digest != joint_export["archive_sha256"]:
        raise ProbeFailure("return browser did not download the verified archive bytes")
    _, joint_archive_evidence = _receive_signed_archive(
        joint_archive,
        WORK / "host-joint-return-archive-inspection",
        target_public_key,
        "host-joint-return-export",
        purpose="return",
    )
    docker_copy(joint_archive, "gitferry-a:/state/source-export/joint-return-real.zip")
    prepared_a = _git_return_worker("gitferry-a", "prepare-joint-a")

    def a_side_writes() -> list[dict[str, Any]]:
        output = docker_service_exec(
            "gitferry-a", ["cat", "/state/source-export/remote-events.jsonl"]
        ).stdout
        return [json.loads(line) for line in output.splitlines()]

    before_issue_post = len(a_side_writes())
    _worker("start-browser-return-fault")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            joint_browser = _run_browser(joint_archive, "return-import", base_url)
    finally:
        _worker("stop-browser")
    operator = _git_return_worker("gitferry-a", "observe-interrupted-joint-a")
    operator_path = WORK / "joint-return-local-operator.json"
    operator_path.write_text(json.dumps(operator))
    writes_before_reconciliation = a_side_writes()
    _worker("start-browser")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            joint_recovery = _run_browser(
                joint_archive, "return-recover", base_url, operator_evidence=operator_path
            )
            joint_recovery_read_only = a_side_writes() == writes_before_reconciliation
            joint_resume = _run_browser(
                joint_archive, "return-resume", base_url, operator_evidence=operator_path
            )
    finally:
        _worker("stop-browser")
    marked_issue_posts = [
        event
        for event in a_side_writes()[before_issue_post:]
        if event["method"] == "POST" and event["path"] == f"/api/v1/repos/{REPOSITORY}/issues"
    ]
    joint_fault_writes = marked_issue_posts == [
        {
            "method": "POST",
            "path": f"/api/v1/repos/{REPOSITORY}/issues",
            "status": 201,
        }
    ]
    writes_before_restart = docker_service_exec(
        "gitferry-a", ["cat", "/state/source-export/remote-events.jsonl"]
    ).stdout
    _worker("start-browser")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            joint_restart = _run_browser(joint_archive, "return-restart", base_url)
            joint_browser_replay = _run_browser(joint_archive, "return-replay", base_url)
    finally:
        _worker("stop-browser")
    writes_after_restart = docker_service_exec(
        "gitferry-a", ["cat", "/state/source-export/remote-events.jsonl"]
    ).stdout
    joint_no_remote_writes_after_restart = writes_before_restart == writes_after_restart
    issue_api = f"/api/v1/repos/{REPOSITORY}/issues/"
    issue_patches = [
        event
        for event in a_side_writes()[before_issue_post:]
        if event["method"] == "PATCH" and event["path"].startswith(issue_api)
    ]
    edited_paths = {event["path"] for event in issue_patches}
    joint_patched_once = (
        len(issue_patches) == 2
        and edited_paths
        == {
            f"{issue_api}{prepared_a['mapped_issue_index']}",
            f"{issue_api}comments/{prepared_a['mapped_comment_id']}",
        }
        and all(event["status"] in {200, 201} for event in issue_patches)
    )
    joint_apply = _git_return_worker("gitferry-a", "verify-joint-a")
    joint_replay = _git_return_worker("gitferry-a", "replay-joint-a")
    variants = _return_archive_variants(joint_archive)
    legacy_approvals = WORK / "legacy-return-variant-digests.json"
    legacy_approvals.write_text(
        json.dumps(
            {
                case: hashlib.sha256(path.read_bytes()).hexdigest()
                for case, path in variants.items()
                if case != "corrupt"
            }
        ),
        encoding="utf-8",
    )
    docker_copy(legacy_approvals, "gitferry-a:/tmp/gitferry-legacy-return-variant-digests.json")
    _worker("approve-legacy-return-variants")
    _worker("start-browser")
    try:
        with browser_tunnel(COMPOSE, service="gitferry-a") as base_url:
            package_rejections = {
                case: _check_desktop_rejection(case, variant, base_url, side="a")
                for case, variant in variants.items()
            }
    finally:
        _worker("stop-browser")
    package_rejections["wrong-recipient"] = wrong_recipient
    (WORK / "git-return-evidence.json").write_text(
        json.dumps(
            {
                "export": return_export,
                "drift": return_drift,
                "live_writer": return_live_writer,
                "desktop_drift": desktop_drift,
                "protected": return_protected,
                "crash": return_crash,
                "recovery": return_recovery,
                "replay": return_replay,
                "joint_source": joint_source,
                "joint_export": joint_export,
                "joint_browser": joint_browser,
                "joint_recovery": joint_recovery,
                "joint_recovery_read_only": joint_recovery_read_only,
                "joint_resume": joint_resume,
                "joint_fault_issue_posts": marked_issue_posts,
                "joint_blocked_child_count": operator["blocked_child_count"],
                "joint_restart": joint_restart,
                "joint_browser_replay": joint_browser_replay,
                "joint_no_remote_writes_after_restart": joint_no_remote_writes_after_restart,
                "joint_issue_and_comment_patches": issue_patches,
                "joint_apply": joint_apply,
                "joint_replay": joint_replay,
                "desktop_package_rejections": package_rejections,
            },
            sort_keys=True,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    runtimes = {}
    image_ids = {}
    for service, context in (("gitferry-a", "source-export"), ("gitferry-b", "package-admission")):
        runtimes[service] = json.loads(
            docker_service_exec(service, ["cat", f"/state/{context}/browser-runtime.json"]).stdout
        )
        container = run([*COMPOSE, "ps", "-q", service]).stdout.strip()
        image_ids[service] = run(
            ["docker", "inspect", "--format", "{{.Image}}", container]
        ).stdout.strip()
    built_image = run(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            os.environ["GITFERRY_IT_RUNTIME_IMAGE"],
        ]
    ).stdout.strip()
    flush_fixture_queues("target", "collision")
    collision_before = _target_worker("collision-snapshot")
    _target_worker("prepare-browser", "collision")
    _target_worker("start-browser", "collision")
    try:
        with browser_tunnel(COMPOSE) as base_url:
            _run_browser(archive_host, "phase1", base_url, evidence_name="collision-upload")
            collision_browser = _run_browser(archive_host, "phase4", base_url)
        collision = _target_worker("collision-result", "collision")
        (WORK / "collision-evidence.json").write_text(
            json.dumps({"before": collision_before, "after": collision}, indent=2)
        )
    finally:
        _target_worker("stop-browser", "collision")
    # Keep bounded, credential-free comparison facts before the runner cleans up
    # the isolated instances, including when a later assertion fails.
    evidence_keys = (
        "status",
        "plan_id",
        "issue_author",
        "issue_author_id",
        "comment_author",
        "comment_author_id",
        "target_author_ids",
        "comment_issue_url",
        "confirmed_metadata_observations",
        "issue_url",
        "issue_html_url",
        "bundle_refs",
        "target_refs",
        "git_visibility",
        "objects",
        "post_count",
        "structure_plan_id",
        "structure_operation_ids_reused",
    )
    (WORK / "package-admission-evidence.json").write_text(
        json.dumps(
            {
                "initial": {key: target_package[key] for key in evidence_keys},
                "replay": target_replay,
                "effective_rights": target_replay["effective_rights"],
            },
            sort_keys=True,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    claims = package.document.get("metadata", {}).get("issue_authors", [])
    manifest_digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    assertions = {
        "source_capture_confirmed": captured["job"]["status"] == "captured",
        "actual_git_bundle_captured": any(
            member.startswith("bundles/") for member in package.files
        ),
        "organization_and_team_captured": bool(package.document["repositories"][0]["organization"])
        and bool(package.document["repositories"][0].get("teams")),
        "issue_comment_distinct_author_claims": len(claims) >= 1
        and claims[0]["author"]["login"] == "issue-author"
        and any(
            obj["origin"]["object_type"] == "issue_comment"
            and obj["author"]["login"] == "comment-author"
            for obj in json.loads(manifest.read_text())["objects"]
        ),
        "manifest_v2_unchanged": captured["manifest_sha256"] == manifest_digest,
        "byte_archive_exact": archive_digest == captured["archive_sha256"]
        and package.digest_sha256 == captured["package_digest"],
        "source_context_cannot_target_or_external": captured["source_target_unreachable"]
        and captured["source_external_unreachable"],
        "capture_has_no_api_writes": not api_writes and bool(captured["git_upload_pack_posts"]),
        "offline_replay_exact": replay["status"] == "captured"
        and replay["package_digest"] == captured["package_digest"]
        and replay["unchanged"],
        "api_queue_background_download": (
            captured["api_queue_status"] in {"queued", "running", "ready"}
            and captured["api_queue_export_id"] == captured["job"]["export_id"]
            and captured["api_delivery"]["status"] == "ready"
            and captured["api_delivery"]["capture_status"] == "captured"
            and captured["api_download"]["archive_sha256"] == captured["archive_sha256"]
            and captured["api_download"]["header_sha256"] == captured["archive_sha256"]
            and captured["api_download"]["archive_bytes"] == captured["archive_bytes"]
            and captured["api_download"]["header_bytes"] == captured["archive_bytes"]
        ),
        "api_restart_replay_no_source_access": (
            replay["api_status"] == "ready"
            and replay["archive_sha256"] == captured["archive_sha256"]
            and replay["no_source_access"]
        ),
        "target_only_archive_verified": received.document["format"]
        == "gitferry.application-package"
        and target_probe.returncode == 0
        and target_details["signed_archive"] is True
        and host_archive_evidence["purpose"] == "provision"
        and host_archive_evidence["archive_sha256"] == archive_digest,
        "signed_archive_trust_a_to_b": (
            target_details["signed_archive"] is True
            and target_details["key_id"] == host_archive_evidence["key_id"]
            and target_package["upload"]["transport_trust"]["status"] == "signed"
        ),
        "signed_archive_trust_b_to_a": (
            return_archive_evidence["purpose"] == "return"
            and return_archive_evidence["key_id"]
            == public_key_id(serialization.load_pem_public_key(target_public_key.read_bytes()))
            and return_replay["transport_trust"]["status"] == "signed"
            and return_replay["transport_trust"]["purpose"] == "return"
            and return_replay["transport_trust"]["key_id"] == return_archive_evidence["key_id"]
            and joint_archive_evidence["purpose"] == "return"
            and joint_archive_evidence["archive_sha256"] == digest
        ),
        "signed_archive_rejections_before_domain_facts": (
            tampered_rejected
            and unapproved_rejected
            and wrong_purpose_rejected
            and set(managed_archive_rejections)
            == {"tampered", "unapproved", "wrong-purpose", "revoked"}
            and all(
                entry.get("status") == "passed" for entry in managed_archive_rejections.values()
            )
        ),
        "source_and_target_databases_independent": (
            captured["source_exports_rows"] == 1
            and target_details["source_exports_rows"] == 0
            and target_details["source_state_absent"]
        ),
        "package_admission_apply_confirmed": target_package["status"] == "confirmed",
        "structure_phase_confirmed_without_bindings_or_memberships": (
            structure["status"] == "confirmed"
            and structure["no_metadata_or_memberships"]
            and structure["no_account_operations"]
            and structure["no_identity_bindings"]
            and structure["no_target_memberships"]
            and structure["account_counts_unchanged"]
        ),
        "late_full_plan_reused_structure_operations": (
            target_package["structure_plan_id"] == structure["plan_id"]
            and target_package["structure_operation_ids_reused"] > 0
        ),
        "native_authors_parent_and_git_refs": (
            target_package["issue_author"] == "ldap-reader"
            and target_package["issue_author_id"]
            == target_package["target_author_ids"]["issue-author"]
            and target_package["comment_author"] == "ldap-writer"
            and target_package["comment_author_id"]
            == target_package["target_author_ids"]["comment-author"]
            # Gitea's comment.issue_url is the parent's web URL; issue.url is
            # its distinct API URL. Compare the returned web relationship.
            and target_package["comment_issue_url"] == target_package["issue_html_url"]
            and target_package["target_refs"] == target_package["bundle_refs"]
        ),
        "target_only_archive_and_external_unreachable": (
            target_package["target_only"] and target_package["external_unreachable"]
        ),
        "package_admission_database_independent": target_package["source_exports_rows"] == 0,
        "no_user_preparation_blocks_metadata": (
            target_package["review_missing_bindings"] and target_package["blocked_without_bindings"]
        ),
        "package_replay_process_restart_no_extra_posts_or_objects": (
            target_replay["replay"]
            and target_replay["runtime_uid"] == 10001
            and target_replay["plan_id"] == target_package["plan_id"]
            and target_replay["plan_reviewed"]
            and target_replay["plan_prepared"]
            and target_replay["same_remote_objects"]
            and target_replay["no_extra_posts"]
            and target_replay["no_extra_objects"]
        ),
        "target_upload_files_only_before_local_setup": (
            target_package["upload"]["status"] == "ready"
            and bool(
                re.fullmatch(
                    r"upload-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    target_package["upload"]["package_ref"],
                )
            )
            and target_package["upload"]["package_ref"] == uploaded["upload_id"]
            and target_package["upload"]["resumed_status"] == "ready"
            and target_package["upload"]["counts_unchanged"]
        ),
        "target_upload_replay_persistent_identity": (
            target_replay["upload_package_ref"] == target_package["upload"]["package_ref"]
            and target_replay["upload_digest"] == target_package["upload"]["digest"]
            and target_replay["upload_archive_sha256"] == captured["archive_sha256"]
            and target_replay["upload_resumed_status"] == "ready"
            and target_replay["upload_counts_unchanged"]
        ),
        "inventory_cancel_restart_same_selection": (
            inventory_process["pid"] != export_process["pid"]
            and inventory_queued["inventory_id"]
            == inventory_boundary["id"]
            == inventory_cancelled["inventory_id"]
            == export_queued["inventory_id"]
            == source_browser["inventory_id"]
            and inventory_boundary["observed_repositories"] == 2
            and inventory_cancelled["status_after_cancel"] == "cancelled"
            and all(
                action in [event["action"] for event in cooperative_inventory_history["events"]]
                for action in ("cancel_requested", "cancelled", "resumed")
            )
            and export_queued["inventory_digest"] == source_browser["inventory_digest"]
        ),
        "export_cancel_restart_confirmed_capture_reused": (
            export_process["pid"] != download_process["pid"]
            and export_queued["export_id"] == stopped_export["id"] == source_browser["export_id"]
            and export_cancelled["status_after_cancel"] == stopped_export["status"] == "cancelled"
            and stopped_export["capture_status"] == "captured"
            and stopped_export["archive_sha256"] is None
            and stopped_export["package_digest"] == captured["package_digest"]
            and stopped_export["remote_calls"] == captured["remote_calls"]
        ),
        "export_process_crash_restart_same_capture_archive": (
            export_crash_process["pid"] != export_recovery_process["pid"]
            and killed_export["status"] == "killed"
            and export_crash_queued["export_id"] == stopped_export["id"]
            and export_crash_queued["export_id"]
            == export_crash_boundary["id"]
            == export_crash_recovery["export_id"]
            and export_crash_boundary["package_digest"] == captured["package_digest"]
            and export_crash_boundary["archive_sha256"]
            == export_crash_recovery["archive_sha256"]
            == export_crash_recovery["downloaded_sha256"]
            and export_crash_recovery["status_after"] == "ready"
            and export_crash_recovery["capture_status"] == "captured"
            and export_crash_recovery["downloaded"]
            and archive_host.is_file()
            and archive_host.stat().st_size > 0
        ),
        "inventory_process_crash_restart_same_selection": (
            inventory_crash_process["pid"] != inventory_recovery_process["pid"]
            and killed_inventory["status"] == "killed"
            and inventory_crash_queued["inventory_id"]
            == inventory_crash_boundary["id"]
            == inventory_crash_recovery["inventory_id"]
            == inventory_crash_history["inventory_id"]
            and inventory_crash_boundary["observed_repositories"] == 2
            and inventory_crash_history["status"] == "ready"
            and [event["action"] for event in inventory_crash_history["events"]].count("recovered")
            == 1
        ),
        "upload_cancel_restart_same_archive_no_admission": (
            stopped_upload_process["pid"] != resumed_upload_process["pid"]
            and upload_cancelled["upload_id"] == stopped_upload["id"] == uploaded["upload_id"]
            and upload_cancelled["archive_sha256"]
            == stopped_upload["archive_sha256"]
            == stopped_upload["boundary_digest"]
            == uploaded["archive_sha256"]
            == archive_digest
            and stopped_upload["error_code"] == "upload-cancelled"
            and uploaded["additional_puts"] == 0
            and not stopped_upload["remote_writes"]
            and not target_package["upload"]["remote_writes"]
            and stopped_upload["domain_facts"]["instances"] == 1
            and not any(
                count
                for table, count in stopped_upload["domain_facts"].items()
                if table != "instances"
            )
            and target_package["upload"]["counts_unchanged"]
        ),
        "intake_process_crash_restart_same_archive_no_duplicate_admission": (
            stopped_upload_process["pid"] != resumed_upload_process["pid"]
            and resumed_upload_process["pid"] != upload_recovery_process["pid"]
            and killed_upload["status"] == "killed"
            and upload_crash_start["upload_id"]
            == upload_crash_boundary["id"]
            == uploaded["upload_id"]
            and upload_crash_start["archive_sha256"]
            == upload_crash_boundary["archive_sha256"]
            == uploaded["archive_sha256"]
            == archive_digest
            and upload_crash_start["additional_puts"] == uploaded["additional_puts"] == 0
            and uploaded["status_after"] == "ready"
            and upload_crash_history["archive_sha256"] == archive_digest
            and sum(event["action"] == "ready" for event in upload_crash_history["events"]) == 1
            and not target_package["upload"]["remote_writes"]
        ),
    }
    assertions["guided_browser_first_import"] = (
        browser["status"] == "passed"
        and browser["confirmed"]
        and browser["keyboard_interactions"] > 0
        and source_browser["keyboard_interactions"] > 0
        and review_browser["keyboard_interactions"] > 0
        and review_browser["storage_estimate_reviewed"]
    )
    assertions["guided_browser_source_export"] = (
        source_browser["status"] == "passed"
        and source_browser["source_capture"]
        and source_browser["downloaded"]
        and source_browser["selected_repository"] == REPOSITORY
        and archive_digest == captured["archive_sha256"]
    )
    assertions["guided_browser_inventory_bound_export"] = (
        source_browser.get("inventory_reviewed") is True
        and source_browser.get("inventory_request_version") == 4
        and captured["job"]["request"].get("version") == 4
        and captured["job"]["request"].get("include_labels") is True
    )
    assertions["guided_browser_target_collision"] = (
        collision_browser["collision_blocked"]
        and collision["blocked"]
        and collision["no_remote_writes"]
        and collision["snapshot"] == collision_before
    )
    assertions["guided_browser_preview_no_remote_write"] = (
        preview["passed"] and preview["no_remote_writes"]
    )
    assertions["guided_selected_set_and_control"] = (
        set(target_package["selected_repositories"]) == {REPOSITORY, REPOSITORY + "-extra"}
        and target_package["unselected_absent"]
        and {item["repository"] for item in package.document["repositories"]}
        == set(target_package["selected_repositories"])
    )
    assertions["guided_browser_production_runtime"] = (
        source_browser["secure_session"]
        and browser["secure_session"]
        and restart["secure_session"]
        and set(image_ids.values()) == {built_image}
        and all(
            runtime["uid"] == 10001
            and runtime["gid"] == 10001
            and runtime["installed_application"]
            and runtime["secure_cookie_policy"]
            and runtime["production_entrypoint"] == "gitferry.server"
            for runtime in runtimes.values()
        )
    )
    assertions["guided_browser_restart_read_only"] = (
        restart["status"] == "passed" and restart["read_only"]
    )
    rights = target_replay["effective_rights"]
    assertions["directory_ldap_reader_clone_allowed"] = rights["reader_clone_allowed"]
    assertions["directory_ldap_reader_push_denied"] = rights["reader_push_denied"]
    assertions["directory_ldap_writer_clone_allowed"] = rights["writer_clone_allowed"]
    assertions["directory_ldap_writer_push_allowed"] = rights["writer_push_allowed"]
    assertions["directory_ldap_outsider_denied"] = rights["outsider_clone_denied"]
    authority = target_replay["authority_snapshot"]
    assertions["directory_functional_users_non_admin"] = authority["all_functional_users_non_admin"]
    assertions["directory_owners_isolated"] = authority["owners_members_only_admin"]
    assertions["directory_intended_team_members"] = authority["intended_team_members"]
    assertions["directory_selected_repository_relations"] = authority[
        "selected_repository_relations"
    ]
    assertions["directory_reader_unit_permissions"] = authority["reader_unit_permissions"]
    assertions["directory_writer_unit_permissions"] = authority["writer_unit_permissions"]
    assertions["structure_account_counts_unchanged"] = (
        structure["account_count_before"] == structure["account_count_after"]
    )
    assertions["git_return_file_only"] = (
        return_export["status"] == "ready"
        and return_archive.is_file()
        and return_recovery["status"] == "confirmed"
        and return_recovery["return_digest"] == return_export["package_digest"]
    )
    assertions["git_return_ref_object_exact"] = (
        return_recovery["remote_oid"] == return_recovery["intended_oid"]
        and return_recovery["final_refs"].get("refs/heads/offline-return")
        == return_export["offline_oid"]
    )
    assertions["git_return_existing_branch_fast_forward"] = (
        return_export["existing_main_advanced"]
        and return_recovery["final_refs"].get("refs/heads/main")
        == return_export["offline_main_oid"]
    )
    assertions["git_return_clone_reachable_object"] = return_recovery["clone_reachable"]
    assertions["git_return_selected_drift_blocks_before_push"] = (
        return_drift["status"] == "blocked"
        and return_drift["no_push"]
        and return_drift["cleanup_restored"]
        and return_drift["persisted_after_live_ref_restored"]
    )
    assertions["git_return_live_writer_after_preflight"] = (
        return_live_writer["status"] == "blocked"
        and return_live_writer["writer_ran"]
        and return_live_writer["lease_rejected"]
        and return_live_writer["rejected_push_halted"]
        and return_live_writer["writer_ref_persisted"]
        and return_live_writer["other_refs_unchanged"]
        and return_live_writer["cleanup_restored"]
        and return_live_writer["control_unchanged"]
    )
    assertions["git_return_protected_ref_blocks_before_push"] = (
        return_protected["status"] == "blocked" and return_protected["no_push"]
    )
    assertions["git_return_lost_response_requires_exact_recovery"] = (
        return_crash["status"] == "expected_crash"
        and return_crash["returncode"] == 42
        and return_recovery["restart_status"] == "outcome_unknown"
        and return_recovery["preview_kept_unknown"]
        and return_recovery["stale_proof_rejected"]
        and return_recovery["preview_ref_and_object"]
        and return_recovery["status"] == "confirmed"
        and return_recovery["wrong_target_rejected"]
    )
    assertions["git_return_replay_restart_no_duplicate"] = (
        return_replay["status"] == "confirmed"
        and return_replay["same_refs"]
        and return_replay["push_attempts"] > 0
        and return_recovery["push_attempts"] == return_replay["push_attempts"]
    )
    assertions["git_return_control_and_network_isolation"] = (
        return_export["source_unreachable"]
        and return_drift["target_unreachable"]
        and return_drift["control_unchanged"]
        and return_protected["control_unchanged"]
    )
    assertions["git_joint_return_v6_file_only"] = (
        joint_export["downloaded"]
        and joint_export["request_version"] == 6
        and joint_archive.is_file()
        and joint_apply["status"] == "confirmed"
        and joint_apply["package_digest"] == joint_export["package_digest"]
        and prepared_a["package_digest"] == joint_apply["package_digest"]
        and joint_source["source_unreachable"]
        and joint_apply["target_unreachable"]
        and joint_browser["blocked_without_bindings"]
        and joint_browser["forward_reference_reviewed"]
        and joint_browser["git_observation_reviewed_before_start"]
        and joint_browser_replay["same_confirmed_plan"]
        and joint_resume["confirmed"]
        and joint_resume["announced_confirmation"]
        and joint_apply["plan_id"]
        == joint_browser["plan_id"]
        == joint_recovery["plan_id"]
        == joint_resume["plan_id"]
        == joint_restart["plan_id"]
        == joint_browser_replay["plan_id"]
        and joint_restart["read_only"]
        and joint_no_remote_writes_after_restart
        and all(
            browser_evidence["secure_session"] and browser_evidence["keyboard_interactions"] > 0
            for browser_evidence in (
                joint_export,
                joint_browser,
                joint_recovery,
                joint_resume,
                joint_restart,
                joint_browser_replay,
            )
        )
    )
    reconciliation_recorded_at = joint_recovery.get("reconciliation_recorded_at")
    assertions["git_joint_reconciliation_timestamp_persisted"] = (
        bool(reconciliation_recorded_at)
        and joint_restart.get("reconciliation_recorded_at") == reconciliation_recorded_at
    )
    assertions["git_joint_return_desktop_unknown_resolution"] = (
        joint_fault_writes
        and joint_patched_once
        and operator["verified_create_response"]
        and joint_browser["outcome_unknown"]
        and joint_browser["blocked_parent"]
        and operator["blocked_child_count"] > 0
        and operator["plan_id"] == joint_browser["plan_id"]
        and joint_recovery["unknown_after_restart"]
        and joint_recovery["wrong_candidate_rejected"]
        and joint_recovery["target_verified_before_confirmation"]
        and joint_recovery["issue_confirmed"]
        and joint_recovery_read_only
        and joint_resume["confirmed"]
    )
    assertions["git_joint_return_desktop_package_rejections"] = all(
        entry["secure_session"]
        and entry["keyboard_interactions"] > 0
        and entry["no_draft_action"]
        and entry["received_sha256"] == entry["archive_sha256"]
        and entry["facts_unchanged"]
        and entry["no_remote_writes"]
        for entry in package_rejections.values()
    )
    assertions["git_joint_return_metadata_identity_and_parent"] = (
        joint_apply["existing_issue_preserved"]
        and joint_apply["issue_author"] == "issue-author"
        and joint_apply["issue_body"] == joint_apply["expected_issue_body"]
        and joint_apply["existing_comment_preserved"]
        and joint_apply["new_issue_child_verified"]
        and joint_apply["new_issue_id"] == joint_source["new_issue_id"]
        and joint_apply["new_issue_title"] == joint_source["new_issue_title"]
        and joint_apply["new_issue_body"] == joint_source["new_issue_body"]
        and joint_apply["new_child_id"] == joint_source["new_child_id"]
        and joint_apply["new_issue_origin_created_at"]
        == joint_source["new_issue_origin_created_at"]
        and joint_apply["new_child_origin_created_at"]
        == joint_source["new_child_origin_created_at"]
        and joint_apply["new_comment_matches"] == 1
        and joint_apply["new_comment_id_matches_mapping"]
        and joint_apply["new_comment_origin_created_at"]
        == joint_source["new_comment_origin_created_at"]
        and joint_apply["new_comment_origin_instance"] == "target"
        and joint_apply["new_comment_origin_id"] == str(joint_source["new_comment_id"])
        and joint_apply["new_comment_parent_origin_instance"] == "source"
        and joint_apply["new_comment_author"] == "comment-author"
        and str(joint_apply["new_comment_issue_url"]).endswith(
            f"/issues/{joint_apply['new_comment_parent_index']}"
        )
    )
    assertions["git_joint_return_git_ref_and_control"] = (
        joint_apply["joint_branch_oid"] == joint_source["branch_oid"]
        and joint_apply["joint_branch_oid"] == joint_apply["expected_joint_branch_oid"]
        and joint_apply["control_unchanged"]
    )
    assertions["git_joint_return_label_definitions"] = (
        joint_apply["label_update_preserved_id"]
        and joint_apply["label_update_applied"]
        and joint_apply["new_label_mapped_verified"]
        and joint_apply["new_label_b_origin_id"] == joint_source["new_label_id"]
        and joint_apply["label_count_increased_once"]
        and joint_apply["control_labels_unchanged"]
    )
    assertions["git_joint_return_issue_label_origins"] = (
        joint_apply["original_assignment_verified"] and joint_apply["returned_assignment_verified"]
    )
    assertions["git_joint_return_release_origins"] = (
        joint_apply["release_identity_and_content_verified"]
        and joint_apply["release_b_origin"] == joint_source["new_release_id"]
        and joint_apply["release_timestamps"]["sender_native"]
        == joint_source["new_release_origin_created_at"]
    )
    assertions["git_joint_return_asset_parents_and_bytes"] = (
        joint_apply["asset_checks"]
        == {
            "offline-issue.png": True,
            "offline-comment.png": True,
            "offline-release.bin": True,
        }
        and {
            name: {"id": facts["origin_id"], "sender_native": facts["sender_native"]}
            for name, facts in joint_apply["asset_timestamps"].items()
        }
        == joint_source["asset_origins"]
    )
    assertions["git_joint_return_replay_no_duplicate"] = (
        joint_replay["status"] == "confirmed"
        and joint_replay["same_plan"]
        and joint_replay["no_local_duplicates"]
        and joint_replay["no_remote_duplicates"]
    )
    from directory_identity_recovery_probe import run as run_identity_recovery

    identity_recovery = run_identity_recovery()
    assertions["directory_claim_drift_restart_blocked"] = (
        identity_recovery["status"] == "passed"
        and identity_recovery["binding_unchanged"]
        and identity_recovery["restored_facts_do_not_reopen"]
    )
    first_identity = identity_recovery["initial"]["directory"]
    second_identity = identity_recovery["writer_initial"]["directory"]
    assertions["directory_equal_login_realms_explicit_bindings"] = (
        first_identity["claim"]["login"] == second_identity["claim"]["login"] == "ldap-reader"
        and all(
            first_identity["claim"][key] != second_identity["claim"][key]
            for key in ("realm_key", "external_id", "dn", "ou_path")
        )
        and first_identity["selection"]["native_source_id"]
        != second_identity["selection"]["native_source_id"]
        and identity_recovery["initial"]["binding_before"]["target_account_id"]
        != identity_recovery["writer_initial"]["binding_before"]["target_account_id"]
    )
    assertions["directory_outage_blocks_without_rebinding"] = (
        identity_recovery["outage"]["status"] == "blocked"
        and identity_recovery["outage"]["after_status"] == "approved"
        and identity_recovery["outage"]["binding_unchanged"]
        and identity_recovery["outage_recovered"]["status"] == "passed"
    )
    assertions["directory_group_drift_requires_review"] = (
        identity_recovery["group_drift"]["changed_groups"]
        and identity_recovery["group_restored"]["after_status"] == "conflict"
        and identity_recovery["group_restored"]["binding_unchanged"]
    )
    flush_fixture_queues("target", "identity-recovery")
    recovery_snapshot = _target_worker("collision-snapshot")
    recovery_events = docker_service_exec(
        "gitferry-b", ["wc", "-l", "/state/package-admission/remote-events.jsonl"]
    ).stdout
    _target_worker("start-browser")
    try:
        with browser_tunnel(COMPOSE) as base_url:
            reviewed = _run_browser(archive_host, "phase6", base_url)
    finally:
        try:
            docker_copy(
                "gitferry-b:/state/package-admission/browser-server.log",
                WORK / "browser-recovery-server.log",
            )
        finally:
            _target_worker("stop-browser")
    from directory_identity_recovery_probe import _worker as identity_worker

    reviewed_bindings = [
        identity_worker("verify", login) for login in ("ldap-reader", "ldap-writer")
    ]
    assertions["directory_recovery_no_transfer_writes"] = (
        recovery_snapshot == _target_worker("collision-snapshot")
        and recovery_events
        == docker_service_exec(
            "gitferry-b", ["wc", "-l", "/state/package-admission/remote-events.jsonl"]
        ).stdout
    )
    identity_recovery["desktop_review"] = reviewed
    identity_recovery["reviewed_bindings"] = reviewed_bindings
    assertions["directory_conflict_desktop_recovery"] = (
        reviewed["explicit_review"] == 2
        and reviewed["persisted_approved"] == 2
        and all(
            value["status"] == "passed" and value["binding_unchanged"]
            for value in reviewed_bindings
        )
    )
    from ad_identity_probe import run as run_ad_identity

    ad_identity = run_ad_identity()
    assertions["directory_ad_identity_drift_restart_blocked"] = ad_identity[
        "status"
    ] == "passed" and all(ad_identity["assertions"].values())
    if set(assertions) != ASSERTIONS or not all(assertions.values()):
        raise ProbeFailure(f"Source export assertions failed: {assertions}")
    return {
        "status": "passed",
        "native_payloads": target_package["native_payloads"],
        "source_browser": source_browser,
        "local_transfer_cancellation": {
            "inventory_boundary": inventory_boundary,
            "inventory_cancelled": inventory_cancelled,
            "inventory_resumed": export_queued,
            "source_processes": [inventory_process, export_process, download_process],
            "export_stopped": stopped_export,
            "upload_stopped": stopped_upload,
            "upload_resumed": uploaded,
            "target_processes": [stopped_upload_process, resumed_upload_process],
            "hard_stops": {
                "inventory": {
                    "before": inventory_crash_process,
                    "killed": killed_inventory,
                    "after": inventory_recovery_process,
                    "id_before": inventory_crash_queued["inventory_id"],
                    "id_at_boundary": inventory_crash_boundary["id"],
                    "id_after": inventory_crash_recovery["inventory_id"],
                    "status_after": inventory_crash_history["status"],
                    "observed_repositories": inventory_crash_boundary["observed_repositories"],
                    "events": [event["action"] for event in inventory_crash_history["events"]],
                    "cooperative_events": [
                        event["action"] for event in cooperative_inventory_history["events"]
                    ],
                },
                "export": {
                    "before": export_crash_process,
                    "killed": killed_export,
                    "after": export_recovery_process,
                    "id_before": export_crash_queued["export_id"],
                    "id_at_boundary": export_crash_boundary["id"],
                    "id_after": export_crash_recovery["export_id"],
                    "status_after": export_crash_recovery["status_after"],
                    "capture_status": export_crash_recovery["capture_status"],
                    "package_digest": export_crash_boundary["package_digest"],
                    "published_archive_sha256": export_crash_boundary["archive_sha256"],
                    "download_header_sha256": export_crash_recovery["archive_sha256"],
                    "downloaded_archive_sha256": export_crash_recovery["downloaded_sha256"],
                },
                "intake": {
                    "before": resumed_upload_process,
                    "killed": killed_upload,
                    "after": upload_recovery_process,
                    "id_before": upload_crash_start["upload_id"],
                    "id_at_boundary": upload_crash_boundary["id"],
                    "id_after": uploaded["upload_id"],
                    "status_after": uploaded["status_after"],
                    "archive_sha256": uploaded["archive_sha256"],
                    "events": [event["action"] for event in upload_crash_history["events"]],
                    "additional_puts": uploaded["additional_puts"],
                },
            },
        },
        "desktop_return_package_rejections": package_rejections,
        "managed_archive_rejections": managed_archive_rejections,
        "desktop_return_drift": desktop_drift,
        "git_return_live_writer": return_live_writer,
        "desktop_return_recovery": {
            "issue_post": marked_issue_posts[0],
            "verified_create_response": operator["verified_create_response"],
            "blocked_children": operator["blocked_child_count"],
            "unknown_after_restart": joint_recovery["unknown_after_restart"],
            "wrong_candidate_rejected": joint_recovery["wrong_candidate_rejected"],
            "verified_before_confirmation": joint_recovery["target_verified_before_confirmation"],
            "issue_confirmed": joint_recovery["issue_confirmed"],
            "reconciliation_recorded_at": reconciliation_recorded_at,
            "reconciliation_recorded_at_after_restart": joint_restart.get(
                "reconciliation_recorded_at"
            ),
            "no_remote_writes_during_confirmation": joint_recovery_read_only,
            "plan_confirmed": joint_resume["confirmed"],
            "forward_reference_reviewed": joint_browser["forward_reference_reviewed"],
            "git_observation_reviewed_before_start": joint_browser[
                "git_observation_reviewed_before_start"
            ],
            "announced_confirmation": joint_resume["announced_confirmation"],
            "browser_replay_confirmed_without_writes": (
                joint_browser_replay["same_confirmed_plan"] and joint_no_remote_writes_after_restart
            ),
            "issue_and_comment_patched_once": joint_patched_once,
            "read_only_after_restart": joint_no_remote_writes_after_restart,
        },
        "identity_recovery": identity_recovery,
        "ad_identity_recovery": ad_identity,
        "assertions": assertions,
        "browser_runtime": runtimes,
        "image_id": built_image,
        "browser_image_ids": image_ids,
        "repository": REPOSITORY,
        "archive": {"sha256": archive_digest, "bytes": archive_host.stat().st_size},
        "limits": [
            "Two selected private repositories and an excluded source control; "
            f"Gitea {PRIMARY_GITEA_VERSION}",
            "Capture is read-only after setup; Git upload-pack POSTs are transport reads",
            "Target import uses one fresh package and synthetic local identity bindings",
        ],
    }
