"""Seed and inspect synthetic local state for the standalone OCI recovery probe."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from gitferry.application_package import write_package
from gitferry.connection_probe import approve_connection
from gitferry.connection_profiles import ConnectionProfile, ProfileService
from gitferry.operations import OperationBlocked, OperationExecutor
from gitferry.package_admission import PackageAdmissions
from gitferry.package_archive import write_package_archive
from gitferry.package_uploads import PackageUploads
from gitferry.recovery_hold import restore_is_held
from gitferry.runtime import RuntimePaths, initialize_runtime
from gitferry.state_store import OriginKey, StateStore, TargetConfirmation
from gitferry.transport_trust import TransportTrust

PACKAGE_ID = "oci-recovery-synthetic"


def package_document() -> dict[str, object]:
    return {
        "format": "gitferry.application-package",
        "schema_version": 1,
        "package_id": PACKAGE_ID,
        "transfer_round_id": "oci-recovery-package-round",
        "producer_version": "0.1.0.dev0",
        "created_at": "2026-11-21T12:00:00Z",
        "mode": "first-import",
        "sender": {"instance_key": "instance-a", "installation_marker": "install-a"},
        "recipient": {"instance_key": "instance-b", "installation_marker": "install-b"},
        "repositories": [
            {
                "origin": {"instance_key": "instance-a", "global_id": "9007199254740993"},
                "repository": "synthetic/selected",
                "organization": {
                    "origin": {"instance_key": "instance-a", "global_id": "42"},
                    "name": "synthetic",
                },
                "teams": [],
                "bundle": None,
            }
        ],
        "realms": [],
        "metadata": None,
        "inventory_complete": False,
        "limitations": ["Synthetic recovery probe package; no external writes."],
        "deletion_semantics": "absence-does-not-delete",
    }


def paths() -> RuntimePaths:
    return RuntimePaths.from_environment()


def seed() -> dict[str, object]:
    runtime = initialize_runtime(paths())
    state = runtime.store
    for key, marker in (("instance-a", "install-a"), ("instance-b", "install-b")):
        state.register_instance(key, f"Synthetic {key}", f"https://{key}.invalid", marker)

    scratch = Path(tempfile.mkdtemp(prefix="gitferry-recovery-probe-"))
    package_dir = scratch / "package"
    package_dir.mkdir(mode=0o700)
    artifact = write_package(package_dir, package_document())
    archive = scratch / "signed-package.zip"
    signer = Ed25519PrivateKey.generate()
    TransportTrust(state).trust_signer(signer.public_key(), "provision")
    write_package_archive(package_dir, archive, signing_key=signer, artifact=artifact)
    uploads = PackageUploads(state, paths(), require_trust=True)
    with uploads.receiving(PACKAGE_ID, archive.stat().st_size) as sink:
        sink.write(archive.read_bytes())
        if sink.finish().get("status") != "ready":
            raise RuntimeError("synthetic signed package did not reach ready state")

    profiles = ProfileService(state)
    profiles.create(
        ConnectionProfile(
            "instance-b", "Synthetic target", "https://instance-b.invalid", "install-b", "synthetic"
        )
    )
    identity = json.dumps(
        {
            "account_id": "1",
            "login": "synthetic",
            "ca_digest": "system-trust",
            "certificate_sha256": "synthetic",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    with state.transaction() as connection:
        connection.execute(
            "INSERT INTO connection_checks VALUES (?,?,?,?,?)",
            ("instance-b", 1, identity, identity, "2026-11-21T12:00:00Z"),
        )
    approve_connection(
        profiles,
        "instance-b",
        expected_revision=1,
        evidence_digest=hashlib.sha256(identity.encode()).hexdigest(),
    )
    admissions = PackageAdmissions(state, paths(), require_trust=True)
    review = admissions.review(PACKAGE_ID, target_instance_key="instance-b", profile_revision=1)
    digest = str(review["digest_sha256"])
    admissions.admit(
        PACKAGE_ID,
        target_instance_key="instance-b",
        profile_revision=1,
        expected_digest=digest,
    )
    admissions.verify_receipt(PACKAGE_ID, target_instance_key="instance-b", expected_digest=digest)
    shutil.rmtree(scratch)

    origin = state.register_origin(OriginKey("instance-a", "synthetic/repo", "issue", "17", 3))
    state.create_transfer_round(
        "oci-recovery-round", "instance-a", "instance-b", "synthetic/repo#17"
    )
    state.create_baseline(
        baseline_id="oci-original",
        transfer_round_id="oci-recovery-round",
        origin_id=origin.id,
        ruleset_name="synthetic-recovery-probe",
        ruleset_version=1,
        baseline={"title": "Original"},
        desired={"title": "Reviewed"},
        observed={"title": "Original"},
        origin_created_at="2026-11-20T10:00:00Z",
        target_native_created_at="2026-11-20T10:05:00Z",
    )
    operation = {
        "origin_id": origin.id,
        "target_instance_key": "instance-b",
        "target_repository_scope": "synthetic/repo",
        "mapping_version": 1,
    }
    state.prepare_operation(
        **operation,
        operation_id="oci-confirmed",
        operation_type="create_issue",
        baseline_id=None,
        intent={"title": "Synthetic confirmed journal entry"},
    )
    state.prepare_operation(
        **operation,
        operation_id="oci-unknown",
        operation_type="update_issue",
        baseline_id="oci-original",
        intent={"title": "Synthetic outcome unknown journal entry"},
    )
    with OperationExecutor(state, "oci-recovery-probe") as executor:
        executor.execute("oci-confirmed", lambda _: TargetConfirmation("71", 8))
        try:
            executor.execute(
                "oci-unknown", lambda _: (_ for _ in ()).throw(RuntimeError("lost response"))
            )
        except OperationBlocked:
            pass
        else:
            raise RuntimeError("synthetic unknown outcome was not retained")
    state.validate_integrity()
    return {"seeded": True, "package_id": PACKAGE_ID, "package_digest": digest}


def verify(*, held: bool) -> dict[str, object]:
    runtime_paths = paths()
    state = StateStore(runtime_paths.state_database)
    artifact_dir = runtime_paths.package_directory / PACKAGE_ID
    manifest = json.loads((artifact_dir / "package.json").read_text(encoding="utf-8"))
    package_digest = hashlib.sha256((artifact_dir / "package.json").read_bytes()).hexdigest()
    if manifest.get("package_id") != PACKAGE_ID:
        raise RuntimeError("restored synthetic package identity differs")
    with state.read_connection() as connection:
        rows = {
            row[0]: row[1]
            for row in connection.execute("SELECT operation_id,status FROM operations")
        }
    receipt = PackageAdmissions(state, runtime_paths, require_trust=True).verify_receipt(
        PACKAGE_ID,
        target_instance_key="instance-b",
        expected_digest=package_digest,
    )
    if rows.get("oci-confirmed") != "confirmed" or rows.get("oci-unknown") != "outcome_unknown":
        raise RuntimeError("restored operation journal differs from synthetic seed")
    actual_hold = restore_is_held(runtime_paths.state_database)
    if actual_hold != held:
        raise RuntimeError("restored runtime hold does not match expected state")
    return {
        "package_id": PACKAGE_ID,
        "package_digest": package_digest,
        "package_signed_and_admitted": receipt.digest_sha256 == package_digest,
        "confirmed_operation": rows["oci-confirmed"],
        "unknown_operation": rows["oci-unknown"],
        "restore_held": actual_hold,
    }


def main() -> None:
    action = sys.argv[1]
    if action == "seed":
        report = seed()
    elif action == "verify-source":
        report = verify(held=False)
    elif action == "verify-restored":
        report = verify(held=True)
    else:
        raise SystemExit("expected seed, verify-source, or verify-restored")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
