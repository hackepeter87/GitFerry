"""Small CLI sharing blueprint application logic with the REST API."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import ssl
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from gitferry import (
    directory_cli,
    identity_cli,
    inventory_cli,
    package_admission_cli,
    package_cli,
    plan_cli,
    profile_cli,
    recovery_cli,
    source_export_cli,
    storage_retention_cli,
)
from gitferry.auth import AuthError, AuthService
from gitferry.blueprints import BlueprintValidationError, load_and_validate
from gitferry.comment_operations import resolve_unknown_comment_operation
from gitferry.connection_probe import ConnectionUnavailable, LocalReferences, probe_connection
from gitferry.connection_profiles import ProfileConflict, ProfileService
from gitferry.gitea_comments import CommentTargetConflict, GiteaCommentClient
from gitferry.gitea_issues import GiteaIssueClient
from gitferry.gitea_metadata import GiteaMetadataClient, MetadataTargetConflict
from gitferry.gitea_provisioning import ProvisioningTargetConflict, verify_technical_administrator
from gitferry.issue_operations import resolve_unknown_issue_operation
from gitferry.metadata_operations import (
    METADATA_OPERATION_TYPES,
    resolve_unknown_metadata_operation,
)
from gitferry.state_store import OperationBlocked, OperationRecord, StateStore, StateStoreError
from gitferry.transport import (
    ManifestValidationError,
    load_transport,
    read_document,
    write_transport,
)
from gitferry.transport_state import admit_transport, record_export
from gitferry.transport_trust import TransportTrust

MAX_EVIDENCE_BYTES = 1024 * 1024
MAX_SECRET_FILE_BYTES = 4096


def _checked_reconciliation_endpoint(
    state: StateStore, operation: OperationRecord, ca_file: Path | None
) -> tuple[str, ssl.SSLContext, Callable[[sqlite3.Connection], None]]:
    profiles = ProfileService(state)
    profile = profiles.get(operation.target_instance_key)
    if not profile.enabled or not profile.locally_approved:
        raise OperationBlocked("reconciliation requires an approved local target connection")
    references = LocalReferences()
    if ca_file is not None and (
        profile.ca_ref is None or references.cas / profile.ca_ref != ca_file.resolve()
    ):
        raise OperationBlocked("reconciliation CA must match the approved local connection")
    checks = probe_connection(
        profiles, profile.instance_key, expected_revision=profile.revision, references=references
    )
    context, ca_digest = references.tls(profile.ca_ref)
    if checks["requires_approval"] or checks["observed_identity"]["ca_digest"] != ca_digest:
        raise OperationBlocked("live target connection differs from the approved local connection")
    with state.read_connection() as connection:
        replicas = connection.execute(
            "SELECT target_global_id FROM object_mappings WHERE target_instance_key=? "
            "AND target_repository_scope=? AND target_object_type='repository'",
            (profile.instance_key, operation.target_repository_scope),
        ).fetchall()
    if len(replicas) != 1:
        raise OperationBlocked("repository has no unique confirmed native identity")
    with GiteaIssueClient(
        profile.base_url,
        username=checks["login"],
        token=references.token(profile.credential_ref),
        verify=context,
    ) as admin:
        if (
            str(verify_technical_administrator(admin.get_authenticated_user(), checks["login"]))
            != checks["account_id"]
        ):
            raise OperationBlocked("live technical account differs from the approved account")
        remote = admin.find_repository(operation.target_repository_scope)
        if remote is None or str(remote.get("id")) != replicas[0]["target_global_id"]:
            raise OperationBlocked("live repository differs from the confirmed local replica")

    def verify_approval(connection: sqlite3.Connection) -> None:
        current = profiles._get(connection, profile.instance_key)
        check = connection.execute(
            "SELECT approved_identity, observed_identity FROM connection_checks "
            "WHERE instance_key=? AND profile_revision=?",
            (profile.instance_key, profile.revision),
        ).fetchone()
        if (
            current != profile
            or check is None
            or not check["approved_identity"]
            or check["approved_identity"] != check["observed_identity"]
            or hashlib.sha256(check["approved_identity"].encode()).hexdigest()
            != checks["evidence_digest"]
        ):
            raise OperationBlocked("local approval changed during reconciliation")

    return profile.base_url, context, verify_approval


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gitferry")
    subparsers = parser.add_subparsers(dest="command", required=True)
    database_default = os.environ.get("GITFERRY_STATE_DB")
    package_cli.configure(subparsers.add_parser("packages"))
    profile_cli.configure(subparsers.add_parser("connections"), database_default)
    plan_cli.configure(subparsers.add_parser("plans"), database_default)
    source_export_cli.configure(subparsers.add_parser("exports"), database_default)
    inventory_cli.configure(subparsers.add_parser("inventories"), database_default)
    package_admission_cli.configure(subparsers.add_parser("intake"), database_default)
    identity_cli.configure(subparsers.add_parser("identities"), database_default)
    directory_cli.configure(subparsers.add_parser("directories"), database_default)
    storage_retention_cli.configure(subparsers.add_parser("storage"), database_default)
    recovery_cli.configure(subparsers.add_parser("recovery"))
    validate = subparsers.add_parser("validate-blueprint")
    validate.add_argument("path", type=Path)

    admin = subparsers.add_parser("admin")
    admin_commands = admin.add_subparsers(dest="admin_command", required=True)
    bootstrap = admin_commands.add_parser("bootstrap")
    bootstrap.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    bootstrap.add_argument("--username", required=True)
    bootstrap.add_argument("--password-file", type=Path, required=True)
    recover = admin_commands.add_parser("recover")
    recover.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    recover.add_argument("--password-file", type=Path, required=True)
    admin_status = admin_commands.add_parser("status")
    admin_status.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )

    state = subparsers.add_parser("state")
    state_commands = state.add_subparsers(dest="state_command", required=True)

    operation = state_commands.add_parser("operation")
    operation.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    operation.add_argument("--operation-id", required=True)

    resolve = state_commands.add_parser("resolve-unknown")
    resolve.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    resolve.add_argument("--operation-id", required=True)
    resolve.add_argument("--target-global-id", required=True)
    resolve.add_argument("--target-issue-index", type=int)
    resolve.add_argument("--observed-intent", type=Path, required=True)
    resolve.add_argument("--evidence", required=True)

    resolve_issue = state_commands.add_parser("resolve-unknown-issue")
    resolve_issue.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    resolve_issue.add_argument("--operation-id", required=True)
    resolve_issue.add_argument("--target-global-id", required=True)
    resolve_issue.add_argument("--target-issue-index", type=int, required=True)
    resolve_issue.add_argument("--username", required=True)
    resolve_issue.add_argument("--password-env", default="GITFERRY_GITEA_PASSWORD")
    resolve_issue.add_argument("--ca-file", type=Path)

    resolve_comment = state_commands.add_parser("resolve-unknown-comment")
    resolve_comment.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    resolve_comment.add_argument("--operation-id", required=True)
    resolve_comment.add_argument("--target-comment-id", required=True)
    resolve_comment.add_argument("--username", required=True)
    resolve_comment.add_argument("--password-env", default="GITFERRY_GITEA_PASSWORD")
    resolve_comment.add_argument("--ca-file", type=Path)

    resolve_metadata = state_commands.add_parser("resolve-unknown-metadata")
    resolve_metadata.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    resolve_metadata.add_argument("--operation-id", required=True)
    resolve_metadata.add_argument("--target-global-id", required=True)
    resolve_metadata.add_argument("--username", required=True)
    resolve_metadata.add_argument("--password-env", default="GITFERRY_GITEA_PASSWORD")
    resolve_metadata.add_argument("--ca-file", type=Path)
    resolve_metadata.add_argument("--evidence", required=True)

    transport = subparsers.add_parser("transport")
    transport_commands = transport.add_subparsers(dest="transport_command", required=True)
    create = transport_commands.add_parser("create")
    create.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    create.add_argument("--local-instance", required=True)
    create.add_argument("--input", type=Path, required=True)
    create.add_argument("--output", type=Path, required=True)
    verify = transport_commands.add_parser("verify")
    verify.add_argument("path", type=Path)
    admit = transport_commands.add_parser("admit")
    admit.add_argument(
        "--database", type=Path, default=database_default, required=database_default is None
    )
    admit.add_argument("--local-instance", required=True)
    admit.add_argument("path", type=Path)
    return parser


def _load_evidence(path: Path) -> dict[str, Any]:
    if path.stat().st_size > MAX_EVIDENCE_BYTES:
        raise ValueError("observed intent evidence is too large")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("observed intent evidence must be a JSON object")
    return value


def _load_password_file(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError("password file cannot be opened safely") from exc
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise ValueError("password file must be a regular file")
        if stat.S_IMODE(details.st_mode) & 0o022:
            raise ValueError("password file must not be writable by group or other users")
        if details.st_size > MAX_SECRET_FILE_BYTES:
            raise ValueError("password file is too large")
        content = bytearray()
        while len(content) <= MAX_SECRET_FILE_BYTES:
            chunk = os.read(descriptor, min(1024, MAX_SECRET_FILE_BYTES + 1 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
        if len(content) > MAX_SECRET_FILE_BYTES:
            raise ValueError("password file is too large")
    finally:
        os.close(descriptor)
    try:
        password = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("password file must contain UTF-8 text") from exc
    if password.endswith("\n"):
        password = password[:-1]
        if password.endswith("\r"):
            password = password[:-1]
    if "\n" in password or "\r" in password or "\x00" in password:
        raise ValueError("password file must contain exactly one line")
    return password


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "packages":
        return package_cli.execute(args)
    if args.command == "connections":
        return profile_cli.execute(args)
    if args.command == "plans":
        return plan_cli.execute(args)
    if args.command == "exports":
        return source_export_cli.execute(args)
    if args.command == "inventories":
        return inventory_cli.execute(args)
    if args.command == "directories":
        return directory_cli.execute(args)
    if args.command == "identities":
        return identity_cli.execute(args)
    if args.command == "storage":
        return storage_retention_cli.execute(args)
    if args.command == "recovery":
        return recovery_cli.execute(args)
    if args.command == "intake":
        return package_admission_cli.execute(args)
    if args.command == "admin":
        try:
            auth = AuthService(StateStore(args.database))
            if args.admin_command == "status":
                print(json.dumps({"bootstrapRequired": not auth.bootstrap_completed()}))
                return 0
            admin_password = _load_password_file(args.password_file)
            if args.admin_command == "bootstrap":
                account = auth.bootstrap_admin(args.username, admin_password)
                print(
                    json.dumps(
                        {
                            "status": "bootstrapped",
                            "username": account.username,
                            "role": account.role,
                        },
                        sort_keys=True,
                    )
                )
                return 0
            account = auth.recover_bootstrap_admin(admin_password)
            print(
                json.dumps(
                    {
                        "status": "recovered",
                        "username": account.username,
                        "sessions": "revoked",
                    },
                    sort_keys=True,
                )
            )
            return 0
        except (OSError, ValueError, AuthError, StateStoreError) as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}, sort_keys=True))
            return 2
    if args.command == "validate-blueprint":
        try:
            document = load_and_validate(args.path)
        except (OSError, BlueprintValidationError) as exc:
            print(json.dumps({"valid": False, "error": str(exc)}))
            return 2
        print(json.dumps({"valid": True, "kind": document["kind"]}))
        return 0
    if args.command == "state":
        try:
            state = StateStore(args.database)
            if args.state_command == "operation":
                operation = state.get_operation(args.operation_id)
                evidence = state.operation_evidence(args.operation_id)
                print(
                    json.dumps(
                        {
                            "operation_id": operation.operation_id,
                            "status": operation.status,
                            "origin_id": operation.origin_id,
                            "target_instance": operation.target_instance_key,
                            "target_repository": operation.target_repository_scope,
                            "operation_type": operation.operation_type,
                            "mapping_version": operation.mapping_version,
                            "baseline_id": operation.baseline_id,
                            "intent_hash": operation.intent_hash,
                            "target": {
                                "global_id": operation.target_global_id,
                                "issue_index": operation.target_issue_index,
                            },
                            "reason": operation.error_reason,
                            **evidence,
                        },
                        sort_keys=True,
                    )
                )
                return 0
            if args.state_command == "resolve-unknown":
                from gitferry.native_operations import NATIVE_OPERATION_TYPES

                existing = state.get_operation(args.operation_id)
                operation_type = existing.operation_type
                if (
                    operation_type in ("create_issue", "update_issue")
                    and "author_binding_id" in existing.intent
                ):
                    raise ValueError(
                        "authored issues require state resolve-unknown-issue "
                        "with live target verification"
                    )
                if operation_type in NATIVE_OPERATION_TYPES:
                    raise ValueError(
                        "native payloads require plans resolve-native with live target verification"
                    )
                if operation_type in METADATA_OPERATION_TYPES:
                    raise ValueError(
                        "portable metadata requires state resolve-unknown-metadata "
                        "with live target verification"
                    )
                if operation_type in ("create_comment", "update_comment"):
                    raise ValueError(
                        "comments require state resolve-unknown-comment "
                        "with live target verification"
                    )
                if operation_type == "push_git_ref":
                    raise ValueError(
                        "Git ref pushes require live target verification; "
                        "generic resolve-unknown cannot confirm push_git_ref"
                    )
                operation = state.resolve_unknown_operation(
                    args.operation_id,
                    target_global_id=args.target_global_id,
                    target_issue_index=args.target_issue_index,
                    observed_intent=_load_evidence(args.observed_intent),
                    evidence=args.evidence,
                )
                print(
                    json.dumps(
                        {
                            "operation_id": operation.operation_id,
                            "status": operation.status,
                            "target": {
                                "global_id": operation.target_global_id,
                                "issue_index": operation.target_issue_index,
                            },
                        },
                        sort_keys=True,
                    )
                )
                return 0
            if args.state_command == "resolve-unknown-metadata":
                password = os.environ.get(args.password_env)
                if password is None:
                    raise ValueError(
                        "metadata reconciliation password environment is unset: "
                        f"{args.password_env}"
                    )
                operation = state.get_operation(args.operation_id)
                endpoint, metadata_verify, validate_target = _checked_reconciliation_endpoint(
                    state, operation, args.ca_file
                )
                metadata_client = GiteaMetadataClient(
                    endpoint,
                    username=args.username,
                    password=password,
                    verify=metadata_verify,
                )
                with metadata_client:
                    resolved = resolve_unknown_metadata_operation(
                        state,
                        metadata_client,
                        args.operation_id,
                        target_global_id=args.target_global_id,
                        evidence=args.evidence,
                        validate_target=validate_target,
                    )
                print(
                    json.dumps(
                        {
                            "operation_id": resolved.operation_id,
                            "status": resolved.status,
                            "target": {
                                "global_id": resolved.target_global_id,
                                "issue_index": resolved.target_issue_index,
                            },
                        },
                        sort_keys=True,
                    )
                )
                return 0
            if args.state_command == "resolve-unknown-issue":
                password = os.environ.get(args.password_env)
                if password is None:
                    raise ValueError(
                        f"issue reconciliation password environment is unset: {args.password_env}"
                    )
                issue_operation = state.get_operation(args.operation_id)
                endpoint, issue_verify, validate_target = _checked_reconciliation_endpoint(
                    state, issue_operation, args.ca_file
                )
                issues = GiteaIssueClient(
                    endpoint,
                    username=args.username,
                    password=password,
                    verify=issue_verify,
                )
                with issues:
                    resolved = resolve_unknown_issue_operation(
                        state,
                        issues,
                        args.operation_id,
                        target_global_id=args.target_global_id,
                        target_issue_index=args.target_issue_index,
                        validate_target=validate_target,
                    )
                print(
                    json.dumps(
                        {
                            "operation_id": resolved.operation_id,
                            "status": resolved.status,
                            "target": {
                                "global_id": resolved.target_global_id,
                                "issue_index": resolved.target_issue_index,
                            },
                        },
                        sort_keys=True,
                    )
                )
                return 0
            if args.state_command == "resolve-unknown-comment":
                password = os.environ.get(args.password_env)
                if password is None:
                    raise ValueError(
                        f"comment reconciliation password environment is unset: {args.password_env}"
                    )
                operation = state.get_operation(args.operation_id)
                endpoint, comment_verify, validate_target = _checked_reconciliation_endpoint(
                    state, operation, args.ca_file
                )
                with GiteaCommentClient(
                    endpoint,
                    username=args.username,
                    password=password,
                    verify=comment_verify,
                ) as comments:
                    resolved = resolve_unknown_comment_operation(
                        state,
                        comments,
                        args.operation_id,
                        target_comment_id=args.target_comment_id,
                        validate_target=validate_target,
                    )
                print(
                    json.dumps(
                        {
                            "operation_id": resolved.operation_id,
                            "status": resolved.status,
                            "target": {
                                "global_id": resolved.target_global_id,
                                "issue_index": resolved.target_issue_index,
                            },
                        },
                        sort_keys=True,
                    )
                )
                return 0
        except (
            OSError,
            ValueError,
            KeyError,
            StateStoreError,
            CommentTargetConflict,
            MetadataTargetConflict,
            ProvisioningTargetConflict,
            ConnectionUnavailable,
            ProfileConflict,
            httpx.HTTPError,
        ) as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}, sort_keys=True))
            return 2
    if args.command == "transport":
        try:
            if args.transport_command == "verify":
                artifact = load_transport(args.path)
                print(
                    json.dumps(
                        {
                            "valid": True,
                            "manifest_id": artifact.document["manifest_id"],
                            "digest_sha256": artifact.digest_sha256,
                            "mode": artifact.document["mode"],
                            "objects": len(artifact.document["objects"]),
                        },
                        sort_keys=True,
                    )
                )
                return 0
            state = StateStore(args.database)
            if args.transport_command == "create":
                artifact = write_transport(args.output, read_document(args.input))
                report = record_export(state, artifact, local_instance_key=args.local_instance)
            else:
                artifact = load_transport(args.path)
                purpose = "return" if artifact.document["mode"] == "return" else "provision"
                # A legacy bare manifest binds its own declared payloads by size and digest.
                TransportTrust(state).allow_legacy(artifact.digest_sha256, purpose)
                report = admit_transport(state, artifact, local_instance_key=args.local_instance)
            print(
                json.dumps(
                    {
                        "manifest_id": report.manifest_id,
                        "digest_sha256": report.digest_sha256,
                        "status": report.status,
                        "origins": list(report.origin_ids),
                        "blocked_operations": list(report.blocked_operations),
                    },
                    sort_keys=True,
                )
            )
            return 0
        except (OSError, ValueError, KeyError, StateStoreError, ManifestValidationError) as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}, sort_keys=True))
            return 2
    return 2
