"""Real file-only Git return using the two independent GitFerry state stores."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import plan_worker
from gitferry.application_package import PackageArtifact, inspect_package
from gitferry.connection_probe import LocalReferences
from gitferry.git_return_operations import reconcile_git_ref_operation
from gitferry.gitea_plan_adapter import GiteaPlanAdapter
from gitferry.label_return import label_origin_id
from gitferry.operations import OperationBlocked, OperationExecutor
from gitferry.package_admission import PackageAdmissions
from gitferry.package_archive import ArchiveEvidence, receive_package_archive
from gitferry.package_trust import archive_policy, record_archive_evidence, verify_package_trust
from gitferry.plan_diagnostics import PreflightBlocked, PreflightCheck
from gitferry.plan_reconciliation import reconcile_plan_operation
from gitferry.plan_runner import PlanRunner
from gitferry.runtime import RuntimePaths
from gitferry.source_export_jobs import SourceExportJobs
from gitferry.state_codec import origin_id
from gitferry.state_store import StateStore
from gitferry.transfer_plans import PlanService


def _receive_trusted_archive(
    state: StateStore, source: Path, destination: Path, package_ref: str
) -> PackageArtifact:
    def persist(artifact: PackageArtifact, evidence: ArchiveEvidence) -> None:
        with state.transaction() as connection:
            record_archive_evidence(connection, package_ref, artifact, evidence)

    return receive_package_archive(
        source,
        destination,
        policy=archive_policy(state),
        before_trusted_publish=persist,
    )


REPOSITORY = "source-export-lab/selected"
CONTROL_REPOSITORY = "source-export-lab/not-selected"
A_ROOT = Path("/state/source-export")
B_ROOT = Path("/state/package-admission")
A_URL = "http://source:3000"
B_URL = "http://target:3000"
B_RETURN_ARCHIVE = B_ROOT / "git-return-real.zip"
A_RETURN_ARCHIVE = A_ROOT / "git-return-real.zip"
A_JOINT_RETURN_ARCHIVE = A_ROOT / "joint-return-real.zip"
ISSUE_ASSET = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jX1sAAAAASUVORK5CYII="
)
RELEASE_ASSET = b"Synthetic B release asset\x00\xfe"


class DiagnosticReturnAdapter(GiteaPlanAdapter):
    """Keep the closed product status while retaining synthetic lab diagnostics."""

    preflight_failure: str | None = None

    def preflight(self, plan: dict[str, Any]) -> None:
        self.check = PreflightCheck.SELECTION
        self.scope = None
        try:
            self._preflight(plan)
        except Exception as exc:
            self.preflight_failure = f"{type(exc).__name__}: {exc}"
            raise PreflightBlocked(self.check, self.scope) from None


def _paths(root: Path) -> RuntimePaths:
    database = root / "state/state.sqlite3"
    return RuntimePaths(database, root / "packages", root / "work")


@contextmanager
def _git_environment(root: Path) -> Iterator[dict[str, str]]:
    script = root / "git-return-askpass.sh"
    script.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  *Username*) printf "%s\\n" "gitferry-admin" ;;\n'
        '  *) printf "%s\\n" "$GITFERRY_RETURN_PASSWORD" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    environment = {
        **os.environ,
        "GIT_ASKPASS": str(script),
        "GIT_ASKPASS_REQUIRE": "force",
        "GIT_TERMINAL_PROMPT": "0",
        "GITFERRY_RETURN_PASSWORD": os.environ["GITFERRY_IT_ADMIN_PASSWORD"],
    }
    try:
        yield environment
    finally:
        script.unlink(missing_ok=True)


def _git_refs(root: Path, base_url: str, repository: str) -> dict[str, str]:
    with _git_environment(root) as environment:
        output = subprocess.run(  # noqa: S603
            [
                shutil.which("git") or "/usr/bin/git",
                "ls-remote",
                "--refs",
                f"{base_url}/{repository}.git",
            ],
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    return {
        ref: oid
        for line in output.splitlines()
        for oid, ref in [line.split("\t", 1)]
        if ref.startswith("refs/")
    }


def _clone_and_verify_return(
    root: Path,
    base_url: str,
    repository: str,
    ref: str,
    oid: str,
    *,
    content_oid: str,
) -> bool:
    """Verify the reconciled ref and offline content through one real clone."""

    with tempfile.TemporaryDirectory(prefix="gitferry-return-clone-", dir=root / "work") as raw:
        clone = Path(raw) / "repository"
        with _git_environment(root) as environment:
            subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "/usr/bin/git",
                    "clone",
                    "--no-checkout",
                    f"{base_url}/{repository}.git",
                    str(clone),
                ],
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(  # noqa: S603
                [shutil.which("git") or "/usr/bin/git", "cat-file", "-e", f"{oid}^{{commit}}"],
                cwd=clone,
                check=True,
                capture_output=True,
                text=True,
            )
            content = subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "/usr/bin/git",
                    "show",
                    "--format=",
                    f"{content_oid}:OFFLINE-RETURN.txt",
                ],
                cwd=clone,
                check=True,
                capture_output=True,
                text=True,
            )
            if content.stdout != "synthetic offline return\n":
                raise RuntimeError("returned clone content differs from the offline commit")
            result = subprocess.run(  # noqa: S603
                [shutil.which("git") or "/usr/bin/git", "ls-remote", "--refs", "origin", ref],
                cwd=clone,
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )
        return any(line.split("\t", 1) == [oid, ref] for line in result.stdout.splitlines())


def _unreachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return False
    except OSError:
        return True


def _admin_repository(base_url: str) -> dict[str, Any]:
    response = httpx.get(
        f"{base_url}/api/v1/repos/{REPOSITORY}",
        auth=("gitferry-admin", os.environ["GITFERRY_IT_ADMIN_PASSWORD"]),
        timeout=20,
        trust_env=False,
    )
    response.raise_for_status()
    return dict(response.json())


def _git_set_return_ref(root: Path, base_url: str, *, delete: bool = False) -> None:
    """Create/remove only the synthetic selected ref used by the drift probe."""

    with tempfile.TemporaryDirectory(prefix="gitferry-drift-", dir=root / "work") as raw:
        clone = Path(raw) / "repository"
        with _git_environment(root) as environment:
            subprocess.run(
                [
                    shutil.which("git") or "/usr/bin/git",
                    "clone",
                    f"{base_url}/{REPOSITORY}.git",
                    str(clone),
                ],
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )
            refspec = (
                ":refs/heads/offline-return"
                if delete
                else "refs/heads/main:refs/heads/offline-return"
            )
            subprocess.run(
                [shutil.which("git") or "/usr/bin/git", "push", "origin", refspec],
                env=environment,
                cwd=clone,
                check=True,
                capture_output=True,
                text=True,
            )


def _set_branch_protection(base_url: str, *, enabled: bool) -> None:
    path = f"{base_url}/api/v1/repos/{REPOSITORY}/branch_protections"
    auth = ("gitferry-admin", os.environ["GITFERRY_IT_ADMIN_PASSWORD"])
    if enabled:
        response = httpx.post(
            path,
            auth=auth,
            json={"rule_name": "offline-return", "enable_push": False},
            timeout=20,
            trust_env=False,
        )
        response.raise_for_status()
    else:
        response = httpx.delete(f"{path}/offline-return", auth=auth, timeout=20, trust_env=False)
        if response.status_code not in (200, 204, 404):
            response.raise_for_status()
    deadline = time.monotonic() + 10
    while True:
        observed = httpx.get(path, auth=auth, timeout=20, trust_env=False)
        observed.raise_for_status()
        rules = observed.json()
        if not isinstance(rules, list):
            raise RuntimeError("branch protection verification returned a non-list response")
        present = any(
            isinstance(rule, dict)
            and (rule.get("rule_name") or rule.get("branch_name")) == "offline-return"
            for rule in rules
        )
        if present is enabled:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("branch protection state did not reach the requested value")
        time.sleep(0.1)


def _create_offline_commit() -> dict[str, str]:
    before = _git_refs(B_ROOT, B_URL, REPOSITORY)
    if "refs/heads/offline-return" in before:
        return before
    with tempfile.TemporaryDirectory(prefix="gitferry-return-", dir=B_ROOT / "work") as raw:
        clone = Path(raw) / "repository"
        with _git_environment(B_ROOT) as environment:
            subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "/usr/bin/git",
                    "clone",
                    f"{B_URL}/{REPOSITORY}.git",
                    str(clone),
                ],
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(  # noqa: S603
                [shutil.which("git") or "/usr/bin/git", "config", "user.name", "Offline User"],
                cwd=clone,
                check=True,
            )
            subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "/usr/bin/git",
                    "config",
                    "user.email",
                    "offline@example.invalid",
                ],
                cwd=clone,
                check=True,
            )
            (clone / "OFFLINE-RETURN.txt").write_text(
                "synthetic offline return\n", encoding="utf-8"
            )
            subprocess.run(  # noqa: S603
                [shutil.which("git") or "/usr/bin/git", "add", "OFFLINE-RETURN.txt"],
                cwd=clone,
                check=True,
            )
            subprocess.run(  # noqa: S603
                [shutil.which("git") or "/usr/bin/git", "commit", "-m", "Offline return"],
                cwd=clone,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "/usr/bin/git",
                    "push",
                    "--atomic",
                    "origin",
                    "HEAD:refs/heads/main",
                    "HEAD:refs/heads/offline-return",
                ],
                env=environment,
                cwd=clone,
                check=True,
                capture_output=True,
                text=True,
            )
    return _git_refs(B_ROOT, B_URL, REPOSITORY)


def export_return() -> dict[str, Any]:
    paths = _paths(B_ROOT)
    state = StateStore(paths.state_database)
    with state.read_connection() as connection:
        receipt = connection.execute(
            "SELECT package_id,digest_sha256 FROM package_receipts ORDER BY received_at LIMIT 1"
        ).fetchone()
    if receipt is None:
        raise RuntimeError("forward package receipt is missing on B")
    before_offline_work = _git_refs(B_ROOT, B_URL, REPOSITORY)
    current = _create_offline_commit()
    repository = _admin_repository(B_URL)
    request = {
        "version": 5,
        "mode": "return",
        "forward_package_id": receipt["package_id"],
        "forward_package_digest": receipt["digest_sha256"],
        "source_instance_key": "target",
        "source_profile_revision": 1,
        "recipient_instance_key": "source",
        "repositories": [{"repository": REPOSITORY, "global_id": str(repository["id"])}],
        "include_metadata": False,
        "include_members": False,
    }
    jobs = SourceExportJobs(
        state,
        paths,
        LocalReferences(B_ROOT / "secrets", B_ROOT),
        require_signing=True,
    )
    capture_failure: list[str] = []
    run_owned = jobs.exports._run_owned

    def observed_run_owned(export_id: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return run_owned(export_id, **kwargs)
        except Exception as error:
            capture_failure.append(f"{type(error).__name__}: {error}")
            raise

    jobs.exports._run_owned = observed_run_owned  # type: ignore[method-assign]
    plan_worker.ROOT = B_ROOT
    plan_worker.URL = B_URL
    with plan_worker.proxy(preserve_origin=True):
        jobs.create("git-return-real", request)
        result = jobs.run_next()
    if result is None or result["status"] != "ready":
        detail = capture_failure[-1] if capture_failure else "no capture exception recorded"
        raise RuntimeError(f"return export did not reach ready: {detail}")
    stream, details = jobs.open_download("git-return-real")
    with stream, B_RETURN_ARCHIVE.open("wb") as output:
        shutil.copyfileobj(stream, output)
    return {
        "status": details["status"],
        "package_digest": details["package_digest"],
        "archive_sha256": details["archive_sha256"],
        "offline_oid": current["refs/heads/offline-return"],
        "offline_main_oid": current["refs/heads/main"],
        "existing_main_advanced": (
            current["refs/heads/main"] != before_offline_work["refs/heads/main"]
        ),
        "source_unreachable": _unreachable("source", 3000),
    }


def apply_return() -> dict[str, Any]:
    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    package_ref = "received-git-return"
    destination = paths.package_directory / package_ref
    if not destination.exists():
        _receive_trusted_archive(state, A_RETURN_ARCHIVE, destination, package_ref)
    admissions = PackageAdmissions(state, paths)
    artifact = admissions.artifact(package_ref)
    admissions.admit(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        expected_digest=artifact.digest_sha256,
    )
    review = admissions.plan_review(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        include_metadata=False,
    )
    plan = admissions.prepare_plan(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        expected_review_digest=review["review_digest"],
        include_metadata=False,
    )
    service = PlanService(state)
    service.queue(plan["plan_id"], plan["digest"])
    before_control = _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY)
    plan_worker.ROOT = A_ROOT
    plan_worker.URL = A_URL
    adapters: list[DiagnosticReturnAdapter] = []

    def adapter(_: dict[str, Any]) -> DiagnosticReturnAdapter:
        created = DiagnosticReturnAdapter(
            state,
            paths,
            LocalReferences(A_ROOT / "secrets", A_ROOT / "ca"),
        )
        adapters.append(created)
        return created

    with plan_worker.proxy(preserve_origin=True):
        result = PlanRunner(service, adapter).run(plan["plan_id"])
    if result["status"] != "confirmed":
        diagnostic = adapters[-1].preflight_failure if adapters else "adapter was not created"
        raise RuntimeError(
            f"return application ended as {result['status']}: {result.get('reason')}; "
            f"synthetic preflight diagnostic: {diagnostic}"
        )
    after = _git_refs(A_ROOT, A_URL, REPOSITORY)
    after_control = _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY)
    with state.read_connection() as connection:
        executing = connection.execute(
            "SELECT count(*) FROM operation_events e JOIN operations o "
            "ON o.operation_id=e.operation_id "
            "WHERE o.operation_type='push_git_ref' AND e.to_status='executing'"
        ).fetchone()[0]
        transport_trust = verify_package_trust(state, connection, package_ref, artifact)
    return {
        "status": result["status"],
        "plan_id": plan["plan_id"],
        "return_digest": artifact.digest_sha256,
        "refs": after,
        "control_unchanged": before_control == after_control,
        "push_attempts": executing,
        "target_unreachable": _unreachable("target", 3000),
        "transport_trust": transport_trust,
    }


def _prepare_return_plan() -> tuple[StateStore, RuntimePaths, PlanService, dict[str, Any], Any]:
    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    package_ref = "received-git-return"
    destination = paths.package_directory / package_ref
    if not destination.exists():
        _receive_trusted_archive(state, A_RETURN_ARCHIVE, destination, package_ref)
    admissions = PackageAdmissions(state, paths)
    artifact = admissions.artifact(package_ref)
    admissions.admit(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        expected_digest=artifact.digest_sha256,
    )
    review = admissions.plan_review(
        package_ref, target_instance_key="source", profile_revision=1, include_metadata=False
    )
    plan = admissions.prepare_plan(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        expected_review_digest=review["review_digest"],
        include_metadata=False,
    )
    service = PlanService(state)
    return state, paths, service, plan, artifact


def _run_return_plan(
    state: StateStore,
    paths: RuntimePaths,
    service: PlanService,
    plan: dict[str, Any],
    *,
    crash_after_remote: bool = False,
    adapter_type: type[DiagnosticReturnAdapter] = DiagnosticReturnAdapter,
) -> dict[str, Any]:
    service.queue(plan["plan_id"], plan["digest"])
    plan_worker.ROOT = A_ROOT
    plan_worker.URL = A_URL

    adapters: list[DiagnosticReturnAdapter] = []

    def adapter(_: dict[str, Any]) -> DiagnosticReturnAdapter:
        created = adapter_type(state, paths, LocalReferences(A_ROOT / "secrets", A_ROOT / "ca"))
        adapters.append(created)
        return created

    def crash() -> None:
        if crash_after_remote:
            os._exit(42)

    with plan_worker.proxy(preserve_origin=True):
        result = PlanRunner(
            service, adapter, after_remote_hook=crash if crash_after_remote else None
        ).run(plan["plan_id"])
    if crash_after_remote:
        diagnostic = adapters[-1].preflight_failure if adapters else "adapter was not created"
        raise RuntimeError(
            "crash hook was not reached: "
            f"plan={result['status']} reason={result.get('reason')} preflight={diagnostic}"
        )
    return result


def drift_return() -> dict[str, Any]:
    state, paths, _, plan, _ = _prepare_return_plan()
    # Persist this negative case in its own local database so the separate success
    # and crash probes never clear or reuse a recorded conflict.
    isolated_database = paths.state_database.with_name("git-return-drift.sqlite3")
    isolated_database.touch(mode=0o600, exist_ok=False)
    with state.read_connection() as source, closing(sqlite3.connect(isolated_database)) as copy:
        source.backup(copy)
    drift_state = StateStore(isolated_database)
    service = PlanService(drift_state)
    control = _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY)
    _git_set_return_ref(A_ROOT, A_URL)
    drifted = _git_refs(A_ROOT, A_URL, REPOSITORY)
    try:
        result = _run_return_plan(drift_state, paths, service, plan)
        after = _git_refs(A_ROOT, A_URL, REPOSITORY)
    finally:
        _git_set_return_ref(A_ROOT, A_URL, delete=True)
    restored = _git_refs(A_ROOT, A_URL, REPOSITORY)
    conflict = next(step for step in result["operations"] if step["status"] == "conflict")
    reopened = StateStore(isolated_database)
    retry = _run_return_plan(reopened, paths, PlanService(reopened), plan)
    incident = reopened.operation_evidence(conflict["operation_id"])["conflicts"][0]
    persisted = (
        incident["type"] == "git_target_drift"
        and incident["evidence"]["observed_state"]
        == {"ref": "refs/heads/offline-return", "object_id": drifted["refs/heads/offline-return"]}
        and retry["status"] == "blocked"
        and reopened.get_operation(conflict["operation_id"]).status == "conflict"
        and _git_refs(A_ROOT, A_URL, REPOSITORY) == restored
    )
    return {
        "status": result["status"],
        "persisted_after_live_ref_restored": persisted,
        "plan_id": plan["plan_id"],
        "operation_id": conflict["operation_id"],
        "ref": "refs/heads/offline-return",
        "original_oid": conflict["intent"]["old_oid"],
        "desired_oid": conflict["intent"]["new_oid"],
        "observed_oid": drifted["refs/heads/offline-return"],
        "reason": result.get("reason"),
        "no_push": after == drifted,
        "cleanup_restored": "refs/heads/offline-return" not in restored,
        "control_unchanged": control == _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY),
        "target_unreachable": _unreachable("target", 3000),
    }


def live_writer_return() -> dict[str, Any]:
    state, paths, _, plan, _ = _prepare_return_plan()
    isolated_database = paths.state_database.with_name("git-return-live-writer.sqlite3")
    isolated_database.touch(mode=0o600, exist_ok=False)
    with state.read_connection() as source, closing(sqlite3.connect(isolated_database)) as copy:
        source.backup(copy)
    writer_state = StateStore(isolated_database)
    service = PlanService(writer_state)
    before = _git_refs(A_ROOT, A_URL, REPOSITORY)
    control = _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY)
    selected_ref = "refs/heads/offline-return"
    if selected_ref in before:
        raise RuntimeError("live-writer probe requires the synthetic return ref to be absent")
    writer_oid = before["refs/heads/main"]
    (selected,) = [step for step in plan["operations"] if step["intent"].get("ref") == selected_ref]
    desired_oid = selected["intent"]["new_oid"]
    if writer_oid == desired_oid or selected["intent"]["old_oid"] is not None:
        raise RuntimeError("live-writer probe requires distinct commits and a create-ref intent")
    operation_id = selected["operation_id"]
    document = plan["document"]
    plan = service.create(
        target_instance_key=document["target_instance_key"],
        profile_revision=document["profile_revision"],
        evidence_digest=document["evidence_digest"],
        round_key=document["round_key"],
        inventory=document["inventory"],
        operation_ids=[operation_id],
        dependencies={operation_id: []},
        required_bytes=document["required_bytes"],
    )
    evidence = {"writer_ran": False, "lease_rejected": False}

    class LiveWriterAdapter(DiagnosticReturnAdapter):
        def preflight(self, selected_plan: dict[str, Any]) -> None:
            super().preflight(selected_plan)
            if self.bundles is None:
                raise RuntimeError("return bundle pusher was not initialized")
            original_run = self.bundles._run_git

            def write_after_preflight(
                args: list[str], *, cwd: Path | None
            ) -> subprocess.CompletedProcess[str]:
                if args and args[0] == "push" and not evidence["writer_ran"]:
                    if (
                        f"--force-with-lease={selected_ref}:" not in args
                        or f"{desired_oid}:{selected_ref}" not in args
                    ):
                        raise RuntimeError("unexpected GitFerry push in the live-writer probe")
                    _git_set_return_ref(A_ROOT, A_URL)
                    evidence["writer_ran"] = True
                    run = subprocess.run

                    def observe_push(*command: Any, **settings: Any) -> Any:
                        try:
                            return run(*command, **settings)
                        except subprocess.CalledProcessError as exc:
                            evidence["lease_rejected"] = any(
                                line.startswith("!\t")
                                and line.split("\t", 2)[1].endswith(f":{selected_ref}")
                                and line.endswith("[rejected] (stale info)")
                                for line in (exc.stdout or "").splitlines()
                                if line.count("\t") == 2
                            )
                            raise

                    with patch.object(subprocess, "run", side_effect=observe_push):
                        return original_run(["push", "--porcelain", *args[1:]], cwd=cwd)
                return original_run(args, cwd=cwd)

            self.bundles._run_git = write_after_preflight

    try:
        result = _run_return_plan(
            writer_state, paths, service, plan, adapter_type=LiveWriterAdapter
        )
        after_writer = _git_refs(A_ROOT, A_URL, REPOSITORY)
    finally:
        if evidence["writer_ran"]:
            _git_set_return_ref(A_ROOT, A_URL, delete=True)
    restored = _git_refs(A_ROOT, A_URL, REPOSITORY)
    evidence.update(
        {
            "writer_ref_persisted": after_writer.get(selected_ref) == writer_oid,
            "other_refs_unchanged": {ref: oid for ref, oid in before.items() if ref != selected_ref}
            == {ref: oid for ref, oid in after_writer.items() if ref != selected_ref},
            "cleanup_restored": restored == before,
            "control_unchanged": control == _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY),
            "rejected_push_halted": result["status"] == "blocked"
            and StateStore(isolated_database).get_operation(operation_id).status
            == "outcome_unknown",
        }
    )
    return {"status": result["status"], **evidence}


def protected_return() -> dict[str, Any]:
    state, paths, service, plan, _ = _prepare_return_plan()
    before = _git_refs(A_ROOT, A_URL, REPOSITORY)
    control = _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY)
    _set_branch_protection(A_URL, enabled=True)
    try:
        result = _run_return_plan(state, paths, service, plan)
        after = _git_refs(A_ROOT, A_URL, REPOSITORY)
    finally:
        _set_branch_protection(A_URL, enabled=False)
    return {
        "status": result["status"],
        "reason": result.get("reason"),
        "no_push": after == before,
        "control_unchanged": control == _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY),
        "target_unchanged": before == after,
    }


def crash_return() -> dict[str, Any]:
    state, paths, service, plan, _ = _prepare_return_plan()
    _run_return_plan(state, paths, service, plan, crash_after_remote=True)
    raise RuntimeError("crash hook unexpectedly returned")


def recover_return() -> dict[str, Any]:
    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    with OperationExecutor(state, "git-return-recovery"):
        pass
    with state.read_connection() as connection:
        unknown = connection.execute(
            "SELECT operation_id FROM operations WHERE operation_type='push_git_ref' "
            "AND status='outcome_unknown' ORDER BY operation_id"
        ).fetchall()
    if len(unknown) != 1:
        raise RuntimeError(f"expected one interrupted Git return operation, got {len(unknown)}")
    operation_id = unknown[0][0]
    operation = state.get_operation(operation_id)
    if operation.status != "outcome_unknown":
        raise RuntimeError(f"expected unknown operation after crash, got {operation.status}")
    repository = _admin_repository(A_URL)
    refs = _git_refs(A_ROOT, A_URL, REPOSITORY)
    live = {
        "target_instance_key": "source",
        "repository_id": str(repository["id"]),
        "repository_scope": REPOSITORY,
        "refs": refs,
    }
    rejected: dict[str, bool] = {}
    for name, candidate in {
        "instance": {**live, "target_instance_key": "wrong"},
        "repository": {**live, "repository_id": "wrong"},
        "scope": {**live, "repository_scope": "wrong/repository"},
        "ref": {**live, "refs": {"refs/heads/other": operation.intent["new_oid"]}},
        "oid": {**live, "refs": {operation.intent["ref"]: "0" * 40}},
    }.items():
        try:
            reconcile_git_ref_operation(
                state,
                operation.operation_id,
                lambda candidate=candidate: candidate,
                evidence=f"wrong {name} rejected",
            )
        except OperationBlocked:
            rejected[name] = True
    plan_worker.ROOT = A_ROOT
    plan_worker.URL = A_URL
    with state.read_connection() as connection:
        plan_id = connection.execute(
            "SELECT plan_id FROM plan_steps WHERE operation_id=?", (operation.operation_id,)
        ).fetchone()[0]
    service = PlanService(state)

    def require_local_halt(_: dict[str, Any]) -> DiagnosticReturnAdapter:
        raise AssertionError("an unresolved Git operation must halt before target preflight")

    blocked = PlanRunner(service, require_local_halt).run(plan_id)
    if blocked["status"] != "blocked":
        raise RuntimeError("interrupted Git plan did not halt before reconciliation")
    plan = service.get(plan_id)
    arguments = dict(
        actor_id="synthetic-local-operator",
        review_session="synthetic-operator-session",
        references=LocalReferences(A_ROOT / "secrets", A_ROOT / "ca"),
        paths=paths,
    )
    candidate = (service, plan_id, operation_id, plan["digest"], str(repository["id"]), None)
    with plan_worker.proxy(preserve_origin=True):
        preview = reconcile_plan_operation(*candidate, **arguments)
        preview_kept_unknown = state.get_operation(operation_id).status == "outcome_unknown"
        try:
            reconcile_plan_operation(
                *candidate,
                expected_proof=preview["proof_digest"].split(".", 1)[0] + "." + "0" * 64,
                **arguments,
            )
        except OperationBlocked:
            stale_proof_rejected = state.get_operation(operation_id).status == "outcome_unknown"
        else:
            stale_proof_rejected = False
        reconcile_plan_operation(*candidate, expected_proof=preview["proof_digest"], **arguments)
    service.queue(plan_id, plan["digest"])

    def adapter(_: dict[str, Any]) -> DiagnosticReturnAdapter:
        return DiagnosticReturnAdapter(
            state, paths, LocalReferences(A_ROOT / "secrets", A_ROOT / "ca")
        )

    with plan_worker.proxy(preserve_origin=True):
        resumed = PlanRunner(service, adapter).run(plan_id)
    final_refs = _git_refs(A_ROOT, A_URL, REPOSITORY)
    offline_oid = final_refs.get("refs/heads/offline-return")
    if offline_oid is None:
        raise RuntimeError("returned offline content ref is missing")
    clone_reachable = _clone_and_verify_return(
        A_ROOT,
        A_URL,
        REPOSITORY,
        operation.intent["ref"],
        str(operation.intent["new_oid"]),
        content_oid=offline_oid,
    )
    with state.read_connection() as connection:
        push_attempts = connection.execute(
            "SELECT count(*) FROM operation_events e JOIN operations o "
            "ON o.operation_id=e.operation_id WHERE o.operation_type='push_git_ref' "
            "AND e.to_status='executing'"
        ).fetchone()[0]
    return {
        "status": resumed["status"],
        "restart_status": operation.status,
        "preview_kept_unknown": preview_kept_unknown,
        "stale_proof_rejected": stale_proof_rejected,
        "preview_ref_and_object": preview["facts"]
        == {"ref": operation.intent["ref"], "object_id": operation.intent["new_oid"]},
        "wrong_target_rejected": all(rejected.values()),
        "rejected": rejected,
        "remote_ref": operation.intent["ref"],
        "remote_oid": refs.get(operation.intent["ref"]),
        "intended_oid": operation.intent["new_oid"],
        "final_refs": final_refs,
        "clone_reachable": clone_reachable,
        "return_digest": PackageAdmissions(state, paths)
        .artifact("received-git-return")
        .digest_sha256,
        "push_attempts": push_attempts,
    }


def replay_return() -> dict[str, Any]:
    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    service = PlanService(state)
    plans = service.list()
    return_plans = [
        plan for plan in plans if plan["document"]["inventory"]["request"]["mode"] == "return"
    ]
    if len(return_plans) != 1:
        raise RuntimeError("expected exactly one durable return plan")
    existing = return_plans[0]
    before = _git_refs(A_ROOT, A_URL, REPOSITORY)
    admissions = PackageAdmissions(state, paths)
    artifact = admissions.artifact("received-git-return")
    admissions.admit(
        "received-git-return",
        target_instance_key="source",
        profile_revision=1,
        expected_digest=artifact.digest_sha256,
    )
    review = admissions.plan_review(
        "received-git-return",
        target_instance_key="source",
        profile_revision=1,
        include_metadata=False,
    )
    replayed = admissions.prepare_plan(
        "received-git-return",
        target_instance_key="source",
        profile_revision=1,
        expected_review_digest=review["review_digest"],
        include_metadata=False,
    )
    if replayed["plan_id"] != existing["plan_id"] or replayed["status"] != "confirmed":
        raise RuntimeError(
            "restart replay did not resolve to the confirmed return plan: "
            f"existing={existing['plan_id']}:{existing['status']} "
            f"replayed={replayed['plan_id']}:{replayed['status']} "
            f"reason={existing.get('reason')} "
            f"existing_digest={existing['document']['inventory']['request'].get('package_digest')} "
            f"artifact_digest={artifact.digest_sha256}"
        )
    after = _git_refs(A_ROOT, A_URL, REPOSITORY)
    with state.read_connection() as connection:
        executing = connection.execute(
            "SELECT count(*) FROM operation_events e JOIN operations o "
            "ON o.operation_id=e.operation_id "
            "WHERE o.operation_type='push_git_ref' AND e.to_status='executing'"
        ).fetchone()[0]
        transport_trust = verify_package_trust(state, connection, "received-git-return", artifact)
    return {
        "status": replayed["status"],
        "same_refs": before == after,
        "push_attempts": executing,
        "transport_trust": transport_trust,
    }


def _remote(
    base_url: str, method: str, path: str, *, username: str = "gitferry-admin", **kwargs: Any
) -> Any:
    password = (
        os.environ["GITFERRY_IT_ADMIN_PASSWORD"]
        if username == "gitferry-admin"
        else os.environ["GITFERRY_IT_USER_PASSWORD"]
    )
    response = httpx.request(
        method,
        base_url + "/api/v1" + path,
        auth=(username, password),
        timeout=20,
        trust_env=False,
        **kwargs,
    )
    response.raise_for_status()
    return response.json() if response.content else None


def prepare_joint_return() -> dict[str, Any]:
    """Create offline work through Gitea before the operator exports it in the browser."""
    from package_admission_worker import remote as target_remote

    issues = _remote(B_URL, "GET", f"/repos/{REPOSITORY}/issues", params={"state": "all"})
    if not issues:
        raise RuntimeError("selected B repository has no imported issue")
    issue = next((item for item in issues if item.get("number") == 1), issues[0])
    issue_number = int(issue["number"])
    old_body = str(issue.get("body") or "")
    changed_issue_body = old_body + "\n\nSynthetic joint return issue edit."
    _remote(
        B_URL,
        "PATCH",
        f"/repos/{REPOSITORY}/issues/{issue_number}",
        json={"body": changed_issue_body},
    )
    comments = _remote(B_URL, "GET", f"/repos/{REPOSITORY}/issues/{issue_number}/comments")
    if not comments:
        raise RuntimeError("selected B issue has no imported comment")
    original_comment = comments[0]
    changed_comment_body = (
        str(original_comment["body"]) + "\n\nSynthetic joint return comment edit."
    )
    _remote(
        B_URL,
        "PATCH",
        f"/repos/{REPOSITORY}/issues/comments/{original_comment['id']}",
        json={"body": changed_comment_body},
    )
    created_comment = target_remote(
        "POST",
        f"/repos/{REPOSITORY}/issues/{issue_number}/comments",
        username="ldap-writer",
        json={"body": "Synthetic comment created on B for joint return."},
    )
    offline_issue = target_remote(
        "POST",
        f"/repos/{REPOSITORY}/issues",
        username="ldap-writer",
        json={
            "title": "B-born desktop return issue",
            "body": "Offline body • Markdown **bold**\nSecond line",
        },
    )
    offline_child = target_remote(
        "POST",
        f"/repos/{REPOSITORY}/issues/{offline_issue['number']}/comments",
        username="ldap-writer",
        json={"body": created_comment["body"]},
    )
    comment_asset = target_remote(
        "POST",
        f"/repos/{REPOSITORY}/issues/comments/{offline_child['id']}/assets",
        username="ldap-writer",
        files={"attachment": ("offline-comment.png", ISSUE_ASSET, "image/png")},
    )
    target_labels = _remote(B_URL, "GET", f"/repos/{REPOSITORY}/labels")
    imported_label = next(label for label in target_labels if label["name"] == "return-label")
    _remote(
        B_URL,
        "PATCH",
        f"/repos/{REPOSITORY}/labels/{imported_label['id']}",
        json={"name": "renamed-on-b", "color": "112233", "description": "Updated on B"},
    )
    new_label = _remote(
        B_URL,
        "POST",
        f"/repos/{REPOSITORY}/labels",
        json={"name": "return-label", "color": "445566", "description": "Created on B"},
    )
    _remote(
        B_URL,
        "PUT",
        f"/repos/{REPOSITORY}/issues/{issue_number}/labels",
        json={"labels": [imported_label["id"], new_label["id"]]},
    )
    releases = target_remote("GET", f"/repos/{REPOSITORY}/releases", username="ldap-writer")
    imported_release = next(item for item in releases if item["tag_name"] == "return-release")
    target_remote(
        "PATCH",
        f"/repos/{REPOSITORY}/releases/{imported_release['id']}",
        username="ldap-writer",
        json={"body": "Updated on B • release"},
    )
    created_release = target_remote(
        "POST",
        f"/repos/{REPOSITORY}/releases",
        username="ldap-writer",
        json={
            "tag_name": "return-release-b",
            "target_commitish": "main",
            "name": "New B release",
            "body": "B-born release",
            "draft": False,
            "prerelease": False,
        },
    )
    created_assets = {comment_asset["name"]: comment_asset}
    for endpoint, filename, data, media_type in (
        (f"issues/{issue_number}/assets", "offline-issue.png", ISSUE_ASSET, "image/png"),
        (
            f"releases/{created_release['id']}/assets",
            "offline-release.bin",
            RELEASE_ASSET,
            "application/octet-stream",
        ),
    ):
        created_assets[filename] = target_remote(
            "POST",
            f"/repos/{REPOSITORY}/{endpoint}",
            username="ldap-writer",
            files={"attachment": (filename, data, media_type)},
        )
    before_refs = _git_refs(B_ROOT, B_URL, REPOSITORY)
    base_oid = before_refs.get("refs/heads/main")
    if base_oid is None:
        raise RuntimeError("B selected repository has no reachable main commit")
    _remote(
        B_URL,
        "POST",
        f"/repos/{REPOSITORY}/branches",
        json={"new_branch_name": "joint-metadata-return", "old_branch_name": "main"},
    )
    after_refs = _git_refs(B_ROOT, B_URL, REPOSITORY)
    if after_refs.get("refs/heads/joint-metadata-return") != base_oid:
        raise RuntimeError("joint return branch did not point to the existing reachable B commit")

    return {
        "issue_number": issue_number,
        "changed_issue_body": changed_issue_body,
        "original_comment_id": original_comment["id"],
        "changed_comment_body": changed_comment_body,
        "new_comment_id": created_comment["id"],
        "new_comment_author": created_comment["user"]["login"],
        "new_comment_origin_created_at": created_comment["created_at"],
        "new_issue_id": str(offline_issue["id"]),
        "new_issue_title": offline_issue["title"],
        "new_issue_body": offline_issue["body"],
        "new_issue_origin_created_at": offline_issue["created_at"],
        "new_child_id": str(offline_child["id"]),
        "new_child_origin_created_at": offline_child["created_at"],
        "branch_oid": after_refs["refs/heads/joint-metadata-return"],
        "new_label_id": str(new_label["id"]),
        "new_release_id": str(created_release["id"]),
        "new_release_origin_created_at": created_release["created_at"],
        "asset_origins": {
            name: {"id": str(asset["id"]), "sender_native": asset.get("created_at")}
            for name, asset in created_assets.items()
        },
        "source_unreachable": _unreachable("source", 3000),
    }


def _joint_transport(paths: RuntimePaths) -> PackageArtifact:
    location = paths.work_directory / "joint-return-inspection"
    if not location.exists():
        return _receive_trusted_archive(
            StateStore(paths.state_database),
            A_JOINT_RETURN_ARCHIVE,
            location,
            "joint-return-inspection",
        )
    return inspect_package(location)


def _joint_plan(service: PlanService, digest: str, *, status: str = "confirmed") -> dict[str, Any]:
    plans = [
        plan
        for plan in service.list()
        if plan["document"]["inventory"]["request"].get("package_digest") == digest
    ]
    if len(plans) != 1 or plans[0]["status"] != status:
        raise RuntimeError(f"joint return must have one {status} application plan")
    return plans[0]


def prepare_joint_target() -> dict[str, Any]:
    """Supply local credentials and observe A before any approval or plan writes."""
    from gitferry.application_package import load_package_metadata

    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    artifact = _joint_transport(paths)
    if artifact.document.get("schema_version") != 6 or not artifact.document.get("metadata"):
        raise RuntimeError("browser download did not deliver the v6 metadata return")
    metadata = load_package_metadata(artifact).document
    for target_login in ("issue-author", "comment-author"):
        token = _remote(
            A_URL,
            "POST",
            f"/users/{target_login}/tokens",
            username=target_login,
            json={
                "name": "joint-return-probe",
                "scopes": [
                    "read:user",
                    "write:repository" if target_login == "comment-author" else "read:repository",
                    "write:issue",
                ],
            },
        )["sha1"]
        secret = A_ROOT / "secrets" / ("joint-return-" + target_login)
        secret.write_text(str(token), encoding="ascii")
        secret.chmod(0o600)
    before_control = _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY)
    labels_before = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/labels")
    releases_before = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/releases")
    before_control_labels = _remote(A_URL, "GET", f"/repos/{CONTROL_REPOSITORY}/labels")
    issue_item = next(
        item
        for item in metadata["objects"]
        if item["origin"]["object_type"] == "issue" and item["origin"]["instance_key"] == "source"
    )
    issue_origin_id = origin_id(
        issue_item["origin"]["instance_key"],
        issue_item["origin"]["repository"],
        "issue",
        issue_item["origin"]["global_id"],
    )
    issue_mapping = state.get_object_mapping(issue_origin_id, "source")
    if issue_mapping.target_issue_index is None:
        raise RuntimeError("joint return issue has no target issue index")
    before_issue = _remote(
        A_URL,
        "GET",
        f"/repos/{REPOSITORY}/issues/{issue_mapping.target_issue_index}",
    )
    existing_comment_item = next(
        item
        for item in metadata["objects"]
        if item["origin"]["object_type"] == "issue_comment"
        and item["origin"]["instance_key"] == "source"
    )
    existing_comment_mapping = state.get_object_mapping(
        origin_id(
            existing_comment_item["origin"]["instance_key"],
            existing_comment_item["origin"]["repository"],
            "comment",
            existing_comment_item["origin"]["global_id"],
        ),
        "source",
    )
    before_comments = _remote(
        A_URL,
        "GET",
        f"/repos/{REPOSITORY}/issues/{issue_mapping.target_issue_index}/comments",
    )
    before_comment = next(
        item
        for item in before_comments
        if str(item["id"]) == existing_comment_mapping.target_global_id
    )
    existing_issues = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues", params={"state": "all"})
    snapshot = {
        "control": before_control,
        "control_labels": before_control_labels,
        "labels": labels_before,
        "releases": releases_before,
        "issue": before_issue,
        "comment": before_comment,
        "issues": len(existing_issues),
        "issue_ids": [str(issue["id"]) for issue in existing_issues],
    }
    (A_ROOT / "joint-return-before.json").write_text(json.dumps(snapshot))
    return {
        "package_digest": artifact.digest_sha256,
        "mapped_issue_index": issue_mapping.target_issue_index,
        "mapped_comment_id": existing_comment_mapping.target_global_id,
    }


def observe_interrupted_joint_return() -> dict[str, Any]:
    """Independently identify the new native A issue for explicit operator reconciliation."""
    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    artifact = _joint_transport(paths)
    plan = _joint_plan(PlanService(state), artifact.digest_sha256, status="blocked")
    pending = [step for step in plan["operations"] if step["status"] == "outcome_unknown"]
    if len(pending) != 1 or pending[0]["operation_type"] != "create_issue":
        raise RuntimeError("interrupted desktop return has no single uncertain issue create")
    operation = pending[0]
    if operation["target_global_id"] is not None:
        raise RuntimeError("interrupted issue unexpectedly has a confirmed native ID")
    execution_events = state.operation_evidence(operation["operation_id"])["events"]
    children = [
        step
        for step in plan["operations"]
        if operation["operation_id"] in plan["document"]["dependencies"][step["operation_id"]]
    ]
    if not any(step["operation_type"] == "create_comment" for step in children) or not all(
        step["status"] == "blocked_parent" and step["target_global_id"] is None for step in children
    ):
        raise RuntimeError("dependent writes did not stop at the uncertain parent")

    snapshot = json.loads((A_ROOT / "joint-return-before.json").read_text())
    issues = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues", params={"state": "all"})
    added = [item for item in issues if str(item["id"]) not in snapshot["issue_ids"]]
    if len(added) != 1 or len(issues) != snapshot["issues"] + 1:
        raise RuntimeError("expected exactly one new native issue after the interrupted request")
    candidate = added[0]
    verified_response = any(
        event["from"] == "prepared"
        and event["to"] == "executing"
        and event["evidence"]
        == {
            "target_global_id": str(candidate["id"]),
            "target_issue_index": candidate["number"],
            "target_native_created_at": candidate["created_at"],
        }
        for event in execution_events
    )
    if not verified_response:
        raise RuntimeError("uncertain issue has no verified response matching the Gitea record")
    if (
        candidate["title"] != operation["intent"]["values"]["title"]
        or candidate["body"] != operation["intent"]["values"]["body"]
        or candidate["user"]["login"] != "comment-author"
    ):
        raise RuntimeError("A's new native ID does not have the independently expected issue facts")
    if _remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues/{candidate['number']}/comments"):
        raise RuntimeError("an unsent dependent comment unexpectedly exists in Gitea")
    prior = snapshot["issue"]
    return {
        "plan_id": plan["plan_id"],
        "operation_id": operation["operation_id"],
        "native_id": str(candidate["id"]),
        "issue_index": candidate["number"],
        "native_author": candidate["user"]["login"],
        "native_title": candidate["title"],
        "native_body": candidate["body"],
        "decoy_id": str(prior["id"]),
        "decoy_index": prior["number"],
        "blocked_child_count": len(children),
        "verified_create_response": verified_response,
    }


def verify_joint_return() -> dict[str, Any]:
    from gitferry.application_package import load_package_metadata

    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    artifact = _joint_transport(paths)
    metadata = load_package_metadata(artifact).document
    applied = _joint_plan(PlanService(state), artifact.digest_sha256)
    snapshot = json.loads((A_ROOT / "joint-return-before.json").read_text())
    before_control = snapshot["control"]
    before_control_labels = snapshot["control_labels"]
    labels_before = snapshot["labels"]
    releases_before = snapshot["releases"]
    before_issue = snapshot["issue"]
    before_comment = snapshot["comment"]
    issue_item = next(
        item
        for item in metadata["objects"]
        if item["origin"]["object_type"] == "issue" and item["origin"]["instance_key"] == "source"
    )
    issue_mapping = state.get_object_mapping(
        origin_id("source", REPOSITORY, "issue", issue_item["origin"]["global_id"]), "source"
    )
    existing_comment_item = next(
        item
        for item in metadata["objects"]
        if item["origin"]["object_type"] == "issue_comment"
        and item["origin"]["instance_key"] == "source"
    )
    existing_comment_mapping = state.get_object_mapping(
        origin_id("source", REPOSITORY, "comment", existing_comment_item["origin"]["global_id"]),
        "source",
    )
    after_control = _git_refs(A_ROOT, A_URL, CONTROL_REPOSITORY)
    issue = _remote(
        A_URL,
        "GET",
        f"/repos/{REPOSITORY}/issues/{issue_mapping.target_issue_index}",
    )
    comments = _remote(
        A_URL,
        "GET",
        f"/repos/{REPOSITORY}/issues/{issue_mapping.target_issue_index}/comments",
    )
    new_comment_body = "Synthetic comment created on B for joint return."
    matching = [item for item in comments if item.get("body") == new_comment_body]
    updated_comment = next(
        item for item in comments if str(item["id"]) == existing_comment_mapping.target_global_id
    )
    refs = _git_refs(A_ROOT, A_URL, REPOSITORY)
    desired_refs = artifact.document["repositories"][0]["comparison"]["desired"]
    expected_branch_oid = desired_refs.get("refs/heads/joint-metadata-return")
    new_comment_item = next(
        item
        for item in metadata["objects"]
        if item["origin"]["object_type"] == "issue_comment"
        and item["origin"]["instance_key"] == "target"
        and item["origin"]["parent_issue_origin"]["instance_key"] == "source"
    )
    new_comment_mapping = state.get_object_mapping(
        origin_id(
            new_comment_item["origin"]["instance_key"],
            new_comment_item["origin"]["repository"],
            "comment",
            new_comment_item["origin"]["global_id"],
        ),
        "source",
    )
    labels_after = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/labels")
    label_map = {label["name"]: label for label in labels_after}
    existing_label = next(label for label in labels_before if label["name"] == "return-label")
    returned_new_label = next(
        item
        for item in artifact.document["return_labels"]
        if item["origin"]["instance_key"] == "target"
    )
    new_label_mapping = state.get_object_mapping(
        label_origin_id(returned_new_label["origin"]), "source"
    )
    original_release = next(
        item for item in releases_before if item["tag_name"] == "return-release"
    )
    returned_releases = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/releases")
    releases_by_tag = {item["tag_name"]: item for item in returned_releases}
    updated_release = releases_by_tag["return-release"]
    new_release = releases_by_tag["return-release-b"]
    new_release_item = next(
        item
        for item in artifact.document["return_releases"]
        if item["origin"]["instance_key"] == "target"
    )
    new_release_origin = new_release_item["origin"]
    new_release_mapping = state.get_object_mapping(
        origin_id("target", REPOSITORY, "release", new_release_origin["global_id"]), "source"
    )
    release_sender = state.get_object_mapping(new_release_mapping.origin_id, "target")
    created_issue_item = next(
        item
        for item in metadata["objects"]
        if item["origin"]["object_type"] == "issue" and item["origin"]["instance_key"] == "target"
    )
    created_issue_origin = origin_id(
        "target", REPOSITORY, "issue", created_issue_item["origin"]["global_id"]
    )
    created_issue_mapping = state.get_object_mapping(created_issue_origin, "source")
    created_issue = _remote(
        A_URL, "GET", f"/repos/{REPOSITORY}/issues/{created_issue_mapping.target_issue_index}"
    )
    created_child_item = next(
        item
        for item in metadata["objects"]
        if item["origin"]["object_type"] == "issue_comment"
        and item["origin"]["parent_issue_origin"]["instance_key"] == "target"
    )
    created_child_origin = origin_id(
        "target", REPOSITORY, "comment", created_child_item["origin"]["global_id"]
    )
    created_child_mapping = state.get_object_mapping(created_child_origin, "source")
    child_rows = _remote(
        A_URL,
        "GET",
        f"/repos/{REPOSITORY}/issues/{created_issue_mapping.target_issue_index}/comments",
    )
    created_child = next(
        item for item in child_rows if str(item["id"]) == created_child_mapping.target_global_id
    )
    asset_expectations = {
        "offline-issue.png": (f"issues/{issue_mapping.target_issue_index}/assets", ISSUE_ASSET),
        "offline-comment.png": (f"issues/comments/{created_child['id']}/assets", ISSUE_ASSET),
        "offline-release.bin": (f"releases/{new_release['id']}/assets", RELEASE_ASSET),
    }
    asset_checks = {}
    asset_timestamps = {}
    for descriptor in artifact.document["return_assets"]:
        asset_name = descriptor["name"]
        asset_endpoint, expected_data = asset_expectations[asset_name]
        identifier = origin_id(
            "target", REPOSITORY, descriptor["kind"], descriptor["origin"]["global_id"]
        )
        mapping = state.get_object_mapping(identifier, "source")
        native_assets = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/{asset_endpoint}")
        native_asset = next(
            asset for asset in native_assets if str(asset["id"]) == mapping.target_global_id
        )
        sender = state.get_object_mapping(identifier, "target")
        parent_origin = descriptor["parent_origin"]
        parent_id = origin_id(
            parent_origin["instance_key"],
            parent_origin["repository"],
            "comment"
            if parent_origin["object_type"] == "issue_comment"
            else parent_origin["object_type"],
            parent_origin["global_id"],
        )
        operation = next(step for step in applied["operations"] if step["origin_id"] == identifier)
        event = state.operation_evidence(operation["operation_id"])["events"][-1]
        asset_checks[asset_name] = (
            state.get_origin(identifier).key.parent_origin_id == parent_id
            and event["evidence"]["observed_state"]["sha256"]
            == hashlib.sha256(expected_data).hexdigest()
            and sender.target_native_created_at == descriptor["source_created_at"]
            and mapping.target_native_created_at == native_asset.get("created_at")
        )
        asset_timestamps[asset_name] = {
            "origin_id": state.get_origin(identifier).key.origin_global_id,
            "sender_native": sender.target_native_created_at,
            "target_native": mapping.target_native_created_at,
        }
    existing_issue_preserved = (
        str(issue["id"]) == str(before_issue["id"])
        and issue["user"]["id"] == before_issue["user"]["id"]
        and issue["user"]["login"] == before_issue["user"]["login"]
        and issue["created_at"] == before_issue["created_at"]
    )
    existing_comment_preserved = (
        str(updated_comment["id"]) == str(before_comment["id"])
        and updated_comment["user"]["id"] == before_comment["user"]["id"]
        and updated_comment["user"]["login"] == before_comment["user"]["login"]
        and updated_comment["created_at"] == before_comment["created_at"]
        and updated_comment.get("issue_url") == before_comment.get("issue_url")
        and updated_comment["body"] == existing_comment_item["comparison"]["current"]["body"]
    )
    return {
        "status": applied["status"],
        "plan_id": applied["plan_id"],
        "package_digest": artifact.digest_sha256,
        "new_issue_id": created_issue_item["origin"]["global_id"],
        "new_issue_title": created_issue["title"],
        "new_issue_body": created_issue["body"],
        "new_child_id": created_child_item["origin"]["global_id"],
        "new_issue_origin_created_at": state.get_origin(created_issue_origin).key.origin_created_at,
        "new_child_origin_created_at": state.get_origin(created_child_origin).key.origin_created_at,
        "new_issue_child_verified": (
            created_issue_mapping.target_global_id == str(created_issue["id"])
            and created_issue_mapping.target_native_created_at == created_issue["created_at"]
            and created_child_mapping.target_native_created_at == created_child["created_at"]
            and state.get_origin(created_child_origin).key.parent_origin_id == created_issue_origin
            and created_issue["body"] == created_issue_item["comparison"]["current"]["body"]
            and created_issue["user"]["login"] == created_child["user"]["login"] == "comment-author"
            and len(child_rows) == len(matching) == 1
            and created_child["body"] == matching[0]["body"]
            and created_child["id"] != matching[0]["id"]
            and created_child["issue_url"].endswith(f"/{created_issue['number']}")
            and len(_remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues", params={"state": "all"}))
            == snapshot["issues"] + 1
        ),
        "issue_id": str(issue["id"]),
        "issue_author": issue["user"]["login"],
        "issue_created_at": issue["created_at"],
        "issue_body": issue.get("body"),
        "expected_issue_body": issue_item["comparison"]["current"]["body"],
        "existing_issue_preserved": existing_issue_preserved,
        "comments": len(comments),
        "existing_comment_preserved": existing_comment_preserved,
        "new_comment_matches": len(matching),
        "new_comment_id_matches_mapping": (
            len(matching) == 1
            and str(matching[0]["id"]) == new_comment_mapping.target_global_id
            and matching[0]["created_at"] == new_comment_mapping.target_native_created_at
        ),
        "new_comment_origin_created_at": state.get_origin(
            new_comment_mapping.origin_id
        ).key.origin_created_at,
        "new_comment_target_native_created_at": new_comment_mapping.target_native_created_at,
        "new_comment_origin_instance": new_comment_item["origin"]["instance_key"],
        "new_comment_origin_id": state.get_origin(
            new_comment_mapping.origin_id
        ).key.origin_global_id,
        "new_comment_parent_origin_instance": new_comment_item["origin"]["parent_issue_origin"][
            "instance_key"
        ],
        "new_comment_author": matching[0]["user"]["login"] if matching else None,
        "new_comment_issue_url": matching[0].get("issue_url") if matching else None,
        "new_comment_parent_index": issue_mapping.target_issue_index,
        "joint_branch_oid": refs.get("refs/heads/joint-metadata-return"),
        "label_update_preserved_id": label_map["renamed-on-b"]["id"] == existing_label["id"],
        "label_update_applied": (
            label_map["renamed-on-b"]["color"].lstrip("#") == "112233"
            and label_map["renamed-on-b"]["description"] == "Updated on B"
        ),
        "new_label_b_origin_id": returned_new_label["origin"]["global_id"],
        "new_label_mapped_verified": (
            new_label_mapping.target_global_id == str(label_map["return-label"]["id"])
            and label_map["return-label"]["description"] == "Created on B"
            and state.get_origin(new_label_mapping.origin_id).key.origin_created_at is None
            and new_label_mapping.target_native_created_at is None
            and "created_at" not in label_map["return-label"]
        ),
        "label_count_increased_once": len(labels_after) == len(labels_before) + 1,
        "release_identity_and_content_verified": (
            updated_release["id"] == original_release["id"]
            and updated_release["created_at"] == original_release["created_at"]
            and updated_release["author"]["id"] == original_release["author"]["id"]
            and updated_release["body"] == "Updated on B • release"
            and new_release_mapping.target_global_id == str(new_release["id"])
            and new_release_mapping.target_native_created_at == new_release["created_at"]
            and release_sender.target_native_created_at == new_release_item["origin_created_at"]
            and new_release["body"] == "B-born release"
            and new_release["author"]["login"] == "comment-author"
            and len(returned_releases) == len(releases_before) + 1
        ),
        "release_b_origin": new_release_origin["global_id"],
        "release_timestamps": {
            "sender_native": release_sender.target_native_created_at,
            "target_native": new_release_mapping.target_native_created_at,
        },
        "asset_checks": asset_checks,
        "asset_timestamps": asset_timestamps,
        "original_assignment_verified": [label["id"] for label in before_issue["labels"]]
        == [existing_label["id"]],
        "returned_assignment_verified": {str(label["id"]) for label in issue["labels"]}
        == {str(existing_label["id"]), new_label_mapping.target_global_id},
        "control_labels_unchanged": before_control_labels
        == _remote(A_URL, "GET", f"/repos/{CONTROL_REPOSITORY}/labels"),
        "expected_joint_branch_oid": expected_branch_oid,
        "control_unchanged": before_control == after_control,
        "target_unreachable": _unreachable("target", 3000),
    }


def replay_joint_return() -> dict[str, Any]:
    """Repeat v6 review/prepare/run and prove package receipt does not duplicate objects."""
    paths = _paths(A_ROOT)
    state = StateStore(paths.state_database)
    artifact = _joint_transport(paths)
    with state.read_connection() as connection:
        receipt = connection.execute(
            "SELECT package_ref FROM package_receipts WHERE digest_sha256=?",
            (artifact.digest_sha256,),
        ).fetchone()
    if receipt is None:
        raise RuntimeError("browser import has no matching receipt")
    package_ref = receipt["package_ref"]
    admissions = PackageAdmissions(state, paths)
    service = PlanService(state)
    plan = _joint_plan(service, artifact.digest_sha256)
    credential_refs = plan["document"]["inventory"]["request"]["author_credential_refs"]
    with state.read_connection() as connection:
        before = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in ("object_origins", "object_mappings", "operations")
        }
    current = _git_refs(A_ROOT, A_URL, REPOSITORY)
    issues = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues", params={"state": "all"})
    issue_count = len(issues)
    labels = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/labels")
    releases = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/releases")
    comment_count = sum(
        len(_remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues/{item['number']}/comments"))
        for item in issues
    )

    admissions.admit(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        expected_digest=artifact.digest_sha256,
    )
    review = admissions.plan_review(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        include_metadata=True,
        author_credential_refs=credential_refs,
    )
    prepared = admissions.prepare_plan(
        package_ref,
        target_instance_key="source",
        profile_revision=1,
        expected_review_digest=review["review_digest"],
        include_metadata=True,
        author_credential_refs=credential_refs,
    )
    if prepared["plan_id"] != plan["plan_id"] or prepared["digest"] != plan["digest"]:
        raise RuntimeError("re-admission and review changed the confirmed joint return plan")

    def unexpected_adapter(_: dict[str, Any]) -> DiagnosticReturnAdapter:
        raise RuntimeError("confirmed replay unexpectedly requested a new adapter")

    replayed = PlanRunner(service, unexpected_adapter).run(prepared["plan_id"])
    with state.read_connection() as connection:
        after = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in ("object_origins", "object_mappings", "operations")
        }
    after_refs = _git_refs(A_ROOT, A_URL, REPOSITORY)
    after_issue_count = len(
        _remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues", params={"state": "all"})
    )
    after_issues = _remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues", params={"state": "all"})
    after_comment_count = sum(
        len(_remote(A_URL, "GET", f"/repos/{REPOSITORY}/issues/{item['number']}/comments"))
        for item in after_issues
    )
    return {
        "status": replayed["status"],
        "same_plan": replayed["plan_id"] == plan["plan_id"],
        "no_local_duplicates": before == after,
        "no_remote_duplicates": (
            current == after_refs
            and issue_count == after_issue_count
            and comment_count == after_comment_count
            and labels == _remote(A_URL, "GET", f"/repos/{REPOSITORY}/labels")
            and releases == _remote(A_URL, "GET", f"/repos/{REPOSITORY}/releases")
            and {entry["id"]: sorted(label["id"] for label in entry["labels"]) for entry in issues}
            == {
                entry["id"]: sorted(label["id"] for label in entry["labels"])
                for entry in after_issues
            }
        ),
        "package_digest": artifact.digest_sha256,
    }


def admission_snapshot(root: Path) -> dict[str, str]:
    state = StateStore(_paths(root).state_database)
    with state.read_connection() as connection:
        rows = {
            table: sorted(
                json.dumps(tuple(row), sort_keys=True)
                for row in connection.execute(f"SELECT * FROM {table}")  # noqa: S608
            )
            for table in (
                "package_receipts",
                "transport_manifests",
                "instances",
                "realms",
                "object_origins",
                "object_mappings",
                "identity_bindings",
                "baselines",
                "transfer_plans",
                "operations",
                "operation_events",
            )
        }
    log = root / "remote-events.jsonl"
    return {
        "facts": hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
        "remote_calls": hashlib.sha256(log.read_bytes() if log.exists() else b"").hexdigest(),
    }


def main() -> None:
    actions = {
        "export-b": export_return,
        "apply-a": apply_return,
        "replay-a": replay_return,
        "drift-a": drift_return,
        "live-writer-a": live_writer_return,
        "protected-a": protected_return,
        "crash-a": crash_return,
        "recover-a": recover_return,
        "prepare-joint-b": prepare_joint_return,
        "prepare-joint-a": prepare_joint_target,
        "observe-interrupted-joint-a": observe_interrupted_joint_return,
        "verify-joint-a": verify_joint_return,
        "replay-joint-a": replay_joint_return,
        "admission-snapshot-a": lambda: admission_snapshot(A_ROOT),
        "admission-snapshot-b": lambda: admission_snapshot(B_ROOT),
    }
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=actions)
    args = parser.parse_args()
    os.environ.setdefault("GITFERRY_SIGNING_KEY_FILE", str(B_ROOT / "transport-signing-key.pem"))
    try:
        print(json.dumps(actions[args.mode](), sort_keys=True))
    except Exception as error:
        evidence = {
            "exception_type": type(error).__name__,
            "message": str(error),
            "frames": [
                {"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
                for frame in traceback.extract_tb(error.__traceback__)
            ],
        }
        if isinstance(error, httpx.HTTPStatusError):
            evidence["http_status"] = error.response.status_code
        print("GITFERRY_PROBE_ERROR " + json.dumps(evidence), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
