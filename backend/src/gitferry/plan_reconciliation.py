"""Plan-bound review and confirmation of an operator-identified Gitea object."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import ssl
import tempfile
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path
from typing import Any

from .comment_operations import verify_unknown_comment_operation
from .connection_probe import LocalReferences, probe_connection
from .connection_profiles import ProfileService
from .git_return_operations import verify_unknown_git_ref
from .gitea_bundles import GiteaBundlePusher
from .gitea_comments import GiteaCommentClient
from .gitea_issues import GiteaIssueClient
from .gitea_metadata import GiteaMetadataClient
from .gitea_provisioning import verify_account, verify_technical_administrator
from .identity_observations import require_current_account
from .issue_operations import verify_unknown_issue_operation
from .metadata_operations import METADATA_OPERATION_TYPES, verify_unknown_metadata_operation
from .operations import OperationExecutor
from .plan_application import PlanRequest, parse_plan_request
from .runtime import RuntimePaths
from .state_codec import canonical_json
from .state_store import (
    RECEIPT_REQUIRED_CREATES,
    OperationBlocked,
    OperationRecord,
    StateStore,
    TargetConfirmation,
)
from .transfer_plans import PlanService

ISSUE_WRITES = frozenset({"create_issue", "update_issue"})
COMMENT_WRITES = frozenset({"create_comment", "update_comment"})
RECONCILABLE_TYPES = ISSUE_WRITES | COMMENT_WRITES | METADATA_OPERATION_TYPES | {"push_git_ref"}
_PROOF_KEY = secrets.token_bytes(32)
_PROOF_LIFETIME = 300


def _repository_id(state: StateStore, request: PlanRequest, operation: OperationRecord) -> str:
    target, scope = operation.target_instance_key, operation.target_repository_scope
    matching = [repo for repo in request.repositories if repo.repository == scope]
    if len(matching) == 1:
        repo = matching[0]
        if state.get_origin(repo.repository_origin_id).key.object_type != "repository":
            raise OperationBlocked("selected repository has an invalid origin")
        mapping = state.get_object_mapping(repo.repository_origin_id, target)
        if mapping.target_repository_scope == scope and (
            request.mode == "first-import"
            or mapping.target_global_id == (repo.return_repository_id or repo.target_repository_id)
        ):
            return mapping.target_global_id
    elif not matching and request.mode == "first-import":
        origin = state.get_origin(operation.origin_id).key
        with state.read_connection() as connection:
            replicas = connection.execute(
                "SELECT m.target_global_id FROM object_mappings AS m "
                "JOIN object_origins AS o USING(origin_id) "
                "WHERE o.object_type='repository' AND o.origin_instance_key=? "
                "AND o.origin_repository_scope=? AND m.target_instance_key=? "
                "AND m.target_repository_scope=?",
                (origin.origin_instance_key, origin.origin_repository_scope, target, scope),
            ).fetchall()
        if len(replicas) == 1:
            return str(replicas[0]["target_global_id"])
    raise OperationBlocked("repository has no unique confirmed native identity")


def reconciliation_available(state: StateStore, plan: dict[str, Any], step: dict[str, Any]) -> bool:
    if (
        plan["status"] not in ("blocked", "failed", "cancelled")
        or step["status"] != "outcome_unknown"
        or step["operation_type"] not in RECONCILABLE_TYPES
        or reconciliation_missing_create_response(state, step)
    ):
        return False
    try:
        request = parse_plan_request(plan["document"]["inventory"]["request"])
        operation = state.get_operation(step["operation_id"])
        return bool(_repository_id(state, request, operation))
    except (KeyError, OperationBlocked, ValueError):
        return False


def reconciliation_missing_create_response(state: StateStore, step: dict[str, Any]) -> bool:
    return (
        step["status"] == "outcome_unknown"
        and step["operation_type"] in RECEIPT_REQUIRED_CREATES
        and not state.has_verified_create_response(step["operation_id"])
    )


def _live_proof(
    state: StateStore,
    plan: dict[str, Any],
    operation: OperationRecord,
    target_global_id: str,
    target_issue_index: int | None,
    references: LocalReferences,
    paths: RuntimePaths | None,
) -> tuple[TargetConfirmation, str | None]:
    request = parse_plan_request(plan["document"]["inventory"]["request"])
    target = operation.target_instance_key
    if target != request.target_instance_key or target != plan["target_instance_key"]:
        raise OperationBlocked("operation target differs from the reviewed selection")
    scope = operation.target_repository_scope
    repository_id = _repository_id(state, request, operation)

    profiles = ProfileService(state)
    evidence = probe_connection(
        profiles, target, expected_revision=plan["profile_revision"], references=references
    )
    if evidence["requires_approval"] or evidence["evidence_digest"] != plan["evidence_digest"]:
        raise OperationBlocked("target connection no longer matches the reviewed plan")
    profile = profiles.get(target)
    if profile.revision != plan["profile_revision"]:
        raise OperationBlocked("target profile revision changed")
    context, ca_digest = references.tls(profile.ca_ref)
    if ca_digest != evidence["observed_identity"]["ca_digest"]:
        raise OperationBlocked("target TLS trust changed")

    with ExitStack() as connections:
        login = evidence["login"]
        token = references.token(profile.credential_ref)
        admin = GiteaIssueClient(profile.base_url, username=login, token=token, verify=context)
        connections.callback(admin.close)
        if (
            str(verify_technical_administrator(admin.get_authenticated_user(), login))
            != evidence["account_id"]
        ):
            raise OperationBlocked("technical account no longer matches the reviewed plan")
        remote = admin.find_repository(scope)
        if remote is None or str(remote.get("id")) != repository_id:
            raise OperationBlocked("live target repository differs from the reviewed identity")

        author = None
        issue_client = admin
        if binding_id := operation.intent.get("author_binding_id"):
            binding = state.get_identity_binding(binding_id)
            if binding.target_instance_key != target:
                raise OperationBlocked("author binding points at another instance")
            token = references.token(request.author_credential_refs[binding_id])
            author = login = binding.target_login
            issue_client = GiteaIssueClient(
                profile.base_url, username=login, token=token, verify=context
            )
            connections.callback(issue_client.close)
            account = issue_client.get_authenticated_user()
            verify_account(account, login, binding.target_account_id)
            require_current_account(state, binding, account, references)

        operation_id = operation.operation_id
        if operation.operation_type == "push_git_ref":
            if paths is None:
                raise OperationBlocked("Git reconciliation requires managed runtime paths")
            if target_global_id != repository_id:
                raise OperationBlocked("the supplied ID is not the selected native repository")
            temporary = Path(
                connections.enter_context(
                    tempfile.TemporaryDirectory(prefix="git-reconcile-", dir=paths.work_directory)
                )
            )
            ca_file = None
            if profile.ca_ref is not None:
                anchors = context.get_ca_certs(binary_form=True)
                if not anchors:
                    raise OperationBlocked("Git reconciliation requires approved trust anchors")
                ca_file = temporary / "approved-ca.pem"
                ca_file.write_text(
                    "".join(ssl.DER_cert_to_PEM_cert(anchor) for anchor in anchors),
                    encoding="ascii",
                )
            git = connections.enter_context(
                GiteaBundlePusher(
                    paths.package_directory,
                    temporary,
                    profile.base_url,
                    login,
                    token,
                    ca_file=ca_file,
                )
            )
            proof = verify_unknown_git_ref(
                operation,
                {
                    "target_instance_key": target,
                    "repository_id": repository_id,
                    "repository_scope": scope,
                    "refs": git.read_repository_refs(scope, expected_repository_id=repository_id),
                },
            )
        elif operation.operation_type in ISSUE_WRITES:
            if target_issue_index is None:
                raise OperationBlocked("repository issue index is required")
            proof = verify_unknown_issue_operation(
                state,
                issue_client,
                operation_id,
                target_global_id=target_global_id,
                target_issue_index=target_issue_index,
            )
        elif operation.operation_type in COMMENT_WRITES:
            comment_client = connections.enter_context(
                GiteaCommentClient(profile.base_url, username=login, token=token, verify=context)
            )
            proof = verify_unknown_comment_operation(
                state, comment_client, operation_id, target_comment_id=target_global_id
            )
        else:
            metadata_client = GiteaMetadataClient(
                profile.base_url, username=login, token=token, verify=context
            )
            connections.callback(metadata_client.close)
            proof = verify_unknown_metadata_operation(
                state, metadata_client, operation_id, target_global_id=target_global_id
            )
        return proof, author


def reconcile_plan_operation(
    service: PlanService,
    plan_id: str,
    operation_id: str,
    digest: str,
    target_global_id: str,
    target_issue_index: int | None,
    *,
    actor_id: str,
    review_session: str,
    expected_proof: str | None = None,
    references: LocalReferences | None = None,
    paths: RuntimePaths | None = None,
) -> dict[str, Any]:
    """Preview target facts or re-read and confirm them in the local journal."""
    state = service.store

    def validate(connection: sqlite3.Connection) -> None:
        service.reconciliation_plan(connection, plan_id, digest, operation_id)

    lock = OperationExecutor(state, "plan-reconciliation") if expected_proof else nullcontext()
    with lock:
        with state.read_connection() as connection:
            plan = service.reconciliation_plan(connection, plan_id, digest, operation_id)
        operation = state.get_operation(operation_id)
        kind = operation.operation_type
        if kind not in RECONCILABLE_TYPES or (kind in ISSUE_WRITES) != (
            target_issue_index is not None
        ):
            raise OperationBlocked("candidate identifier does not match the operation type")
        proof, author = _live_proof(
            state,
            plan,
            operation,
            target_global_id,
            target_issue_index,
            references or LocalReferences(),
            paths,
        )
        state.check_reconciliation_target(
            operation_id,
            proof.target_global_id,
            proof.target_issue_index,
            proof.target_native_created_at,
        )
        parent = None
        if parent_origin := operation.intent.get("parent_origin_id"):
            parent = state.get_object_mapping(
                parent_origin, operation.target_instance_key
            ).target_global_id
        facts = proof.observed_state
        if kind == "push_git_ref":
            facts = {"ref": operation.intent["ref"], "object_id": operation.intent["new_oid"]}
        elif kind in ISSUE_WRITES:
            facts = operation.intent["values"]
        elif kind in COMMENT_WRITES:
            facts = {"body": operation.intent["body"]}
        review = {
            "target_instance_key": operation.target_instance_key,
            "target_repository_scope": operation.target_repository_scope,
            "target_global_id": proof.target_global_id,
            "target_issue_index": proof.target_issue_index,
            "operation_type": kind,
            "origin_id": operation.origin_id,
            "author_login": author,
            "parent_global_id": parent,
            "facts": facts or {},
            "native_created_at": proof.target_native_created_at,
        }
        issued = str(int(time.monotonic()))
        if expected_proof is not None:
            issued, separator, _signature = expected_proof.partition(".")
            if (
                not separator
                or not issued.isascii()
                or not issued.isdecimal()
                or len(issued) > 14
                or not 0 <= time.monotonic() - int(issued) < _PROOF_LIFETIME
            ):
                raise OperationBlocked("target evidence has expired; review again")
        signature = hmac.new(
            _PROOF_KEY,
            canonical_json(
                {
                    "issued": issued,
                    "session": review_session,
                    "plan": digest,
                    "operation": operation_id,
                    "operator": actor_id,
                    "target": review,
                }
            ).encode(),
            hashlib.sha256,
        ).hexdigest()
        proof_token = f"{issued}.{signature}"
        if expected_proof is None:
            return dict(review, proof_digest=proof_token)
        if not hmac.compare_digest(expected_proof, proof_token):
            raise OperationBlocked("target evidence changed after review")
        audit_digest = hashlib.sha256(proof_token.encode()).hexdigest()
        state.resolve_unknown_operation(
            operation_id,
            target_global_id=proof.target_global_id,
            target_issue_index=proof.target_issue_index,
            target_native_created_at=proof.target_native_created_at,
            observed_intent=operation.intent,
            observed_state=proof.observed_state,
            evidence=f"operator {actor_id} confirmed live plan evidence {audit_digest}",
            validate_plan=validate,
        )
        return service.get(plan_id)
