"""Authenticated HTTP boundary for durable transfer plans."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool

from gitferry.auth_api import (
    AuthBoundaryError,
    AuthCookieSettings,
    admin_csrf_dependency,
    require_authenticated,
)
from gitferry.connection_probe import ConnectionUnavailable
from gitferry.connection_profiles import ProfileConflict
from gitferry.gitea_bundles import GiteaBundleError
from gitferry.gitea_comments import CommentTargetConflict
from gitferry.gitea_metadata import MetadataTargetConflict
from gitferry.gitea_provisioning import ProvisioningTargetConflict
from gitferry.operations import ExecutorBusy
from gitferry.package_admission import prepare_operator_plan
from gitferry.plan_reconciliation import (
    ISSUE_WRITES,
    reconcile_plan_operation,
    reconciliation_available,
    reconciliation_missing_create_response,
)
from gitferry.profile_api import MAX_CONFIGURATION_BYTES, parse_configuration
from gitferry.runtime import RuntimePaths
from gitferry.state_store import OperationBlocked, StateStore, StateStoreError
from gitferry.transfer_plans import PlanConflict, PlanService
from gitferry.transport_trust import TransportTrustBusy


def _admin_read(settings: AuthCookieSettings) -> Callable[[Request], None]:
    def dependency(request: Request) -> None:
        if not require_authenticated(request, settings).is_admin:
            raise AuthBoundaryError(403, "admin_required", "Administrator access required")

    return dependency


async def _json_body(request: Request) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
        raise AuthBoundaryError(415, "json_required", "JSON request required")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_CONFIGURATION_BYTES:
            raise AuthBoundaryError(413, "request_too_large", "Plan request is too large")
        body.extend(chunk)
    return parse_configuration(bytes(body))


def _reconciliation_actions(state: StateStore, plan: dict[str, Any]) -> dict[str, Any]:
    for operation in plan["operations"]:
        kind = operation["operation_type"]
        operation["reconciliation"] = (
            {"requires_issue_index": kind in ISSUE_WRITES}
            if reconciliation_available(state, plan, operation)
            else None
        )
        if reconciliation_missing_create_response(state, operation):
            operation["reconciliation_blocker"] = "create_response_unavailable"
    return plan


def create_plan_router(settings: AuthCookieSettings) -> APIRouter:
    router = APIRouter(prefix="/api/v1/plans", dependencies=[Depends(_admin_read(settings))])
    write = [Depends(admin_csrf_dependency(settings))]

    def service(request: Request) -> PlanService:
        runtime = getattr(request.app.state, "runtime", None)
        if runtime is not None:
            return PlanService(runtime.store)
        auth = getattr(request.app.state, "auth", None)
        if auth is None:
            raise AuthBoundaryError(503, "state_unavailable", "Local state is unavailable")
        return PlanService(auth.state)

    def worker(request: Request) -> Any:
        value = getattr(request.app.state, "plan_worker", None)
        if value is None or value.thread.is_alive() is False:
            raise AuthBoundaryError(503, "worker_unavailable", "Plan worker is unavailable")
        return value

    @router.get("")
    def plans(request: Request) -> list[dict[str, Any]]:
        try:
            plans = service(request)
            return [_reconciliation_actions(plans.store, plan) for plan in plans.list()]
        except (PlanConflict, StateStoreError):
            raise AuthBoundaryError(
                503, "state_unavailable", "Local state is unavailable"
            ) from None

    @router.get("/{plan_id}")
    def get_plan(plan_id: str, request: Request) -> dict[str, Any]:
        try:
            plans = service(request)
            return _reconciliation_actions(plans.store, plans.get(plan_id))
        except PlanConflict:
            raise AuthBoundaryError(404, "plan_not_found", "Transfer plan not found") from None
        except StateStoreError:
            raise AuthBoundaryError(
                503, "state_unavailable", "Local state is unavailable"
            ) from None

    @router.get("/{plan_id}/operations/{operation_id}/evidence")
    def operation_evidence(plan_id: str, operation_id: str, request: Request) -> dict[str, Any]:
        try:
            return service(request).operation_review(plan_id, operation_id)
        except PlanConflict:
            raise AuthBoundaryError(
                404, "operation_not_found", "Operation not found in this plan"
            ) from None
        except StateStoreError:
            raise AuthBoundaryError(
                503, "state_unavailable", "Local state is unavailable"
            ) from None

    @router.post("/prepare", dependencies=write)
    async def prepare(request: Request) -> dict[str, Any]:
        try:
            store = service(request).store
            runtime = getattr(request.app.state, "runtime", None)
            paths = RuntimePaths.from_environment() if runtime is None else runtime.paths
            values = await _json_body(request)
            plan = await run_in_threadpool(prepare_operator_plan, store, paths, values)
            return _reconciliation_actions(service(request).store, plan)
        except TransportTrustBusy:
            raise AuthBoundaryError(
                409, "writer_busy", "Another local operation is active"
            ) from None
        except (ValueError, KeyError, OperationBlocked, ProvisioningTargetConflict, PlanConflict):
            raise AuthBoundaryError(
                422, "invalid_plan", "Transfer plan selection is invalid or unavailable"
            ) from None
        except StateStoreError:
            raise AuthBoundaryError(
                503, "state_unavailable", "Local state is unavailable"
            ) from None

    @router.post("/{plan_id}/queue", dependencies=write)
    async def queue(plan_id: str, request: Request) -> dict[str, Any]:
        worker(request)
        try:
            value = await _json_body(request)
            if set(value) not in ({"digest"}, {"digest", "preview_generation"}) or not isinstance(
                value["digest"], str
            ):
                raise PlanConflict("Invalid queue request")
            if "preview_generation" in value and (
                type(value["preview_generation"]) is not int or value["preview_generation"] < 1
            ):
                raise PlanConflict("Invalid prerequisite review generation")
            result = service(request).queue(
                plan_id, value["digest"], preview_generation=value.get("preview_generation")
            )
            request.app.state.plan_worker.wake.set()
            return _reconciliation_actions(service(request).store, result)
        except PlanConflict:
            raise AuthBoundaryError(
                409,
                "plan_conflict",
                "Transfer plan cannot be queued. Refresh and review the plan and prerequisites.",
            ) from None
        except StateStoreError:
            raise AuthBoundaryError(
                503, "state_unavailable", "Local state is unavailable"
            ) from None

    @router.post("/{plan_id}/preview", dependencies=write)
    async def preview(plan_id: str, request: Request) -> dict[str, Any]:
        worker(request)
        try:
            value = await _json_body(request)
            if set(value) != {"digest"} or not isinstance(value["digest"], str):
                raise PlanConflict("Invalid prerequisite review request")
            result = service(request).request_preview(plan_id, value["digest"])
            request.app.state.plan_worker.wake.set()
            return _reconciliation_actions(service(request).store, result)
        except PlanConflict:
            raise AuthBoundaryError(
                409,
                "preview_conflict",
                "Review the current plan and local approval before checking the target",
            ) from None
        except StateStoreError:
            raise AuthBoundaryError(
                503, "state_unavailable", "Local state is unavailable"
            ) from None

    @router.post(
        "/{plan_id}/operations/{operation_id}/reconciliation/{action}",
        dependencies=write,
    )
    async def reconcile(
        plan_id: str, operation_id: str, action: str, request: Request
    ) -> dict[str, Any]:
        if action not in ("preview", "confirm"):
            raise AuthBoundaryError(404, "unknown_action", "Unknown reconciliation action")
        value = await _json_body(request)
        needed = {"digest", "target_global_id"}
        if action == "confirm":
            needed.add("proof_digest")
        issue_index = value.get("target_issue_index")
        if (
            set(value) - needed - {"target_issue_index"}
            or needed - set(value)
            or not isinstance(value["digest"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", value["digest"])
            or not isinstance(value["target_global_id"], str)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", value["target_global_id"])
            or (
                "target_issue_index" in value
                and (type(issue_index) is not int or not 1 <= issue_index <= 2**53 - 1)
            )
            or (
                action == "confirm"
                and (
                    not isinstance(value["proof_digest"], str)
                    or not re.fullmatch(r"[0-9]{1,14}\.[a-f0-9]{64}", value["proof_digest"])
                )
            )
        ):
            raise AuthBoundaryError(422, "invalid_candidate", "Enter valid native object IDs")
        try:
            runtime = getattr(request.app.state, "runtime", None)
            principal = require_authenticated(request, settings)
            result = await run_in_threadpool(
                reconcile_plan_operation,
                service(request),
                plan_id,
                operation_id,
                value["digest"],
                value["target_global_id"],
                issue_index,
                actor_id=principal.account_id,
                review_session=principal.session_id,
                expected_proof=value.get("proof_digest"),
                paths=runtime.paths if runtime is not None else None,
            )
            return (
                _reconciliation_actions(service(request).store, result)
                if action == "confirm"
                else result
            )
        except (
            PlanConflict,
            StateStoreError,
            CommentTargetConflict,
            GiteaBundleError,
            MetadataTargetConflict,
            ProvisioningTargetConflict,
            ConnectionUnavailable,
            ProfileConflict,
            ExecutorBusy,
            httpx.HTTPError,
            KeyError,
            ValueError,
            OSError,
        ):
            raise AuthBoundaryError(
                409,
                "reconciliation_unverified",
                "The target could not be verified against this plan. Refresh and check the IDs, "
                "connection approval and target state before reviewing again.",
            ) from None

    @router.post("/{plan_id}/cancel", dependencies=write)
    def cancel(plan_id: str, request: Request) -> dict[str, Any]:
        try:
            plans = service(request)
            return _reconciliation_actions(plans.store, plans.cancel(plan_id))
        except PlanConflict:
            raise AuthBoundaryError(404, "plan_not_found", "Transfer plan not found") from None
        except StateStoreError:
            raise AuthBoundaryError(
                503, "state_unavailable", "Local state is unavailable"
            ) from None

    return router


__all__ = ["create_plan_router"]
