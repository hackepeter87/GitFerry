"""Authenticated administration API for local transport trust decisions."""

from __future__ import annotations

import base64
import binascii
import sqlite3
from collections.abc import Callable
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, Depends, Request

from gitferry.auth_api import (
    AuthBoundaryError,
    AuthCookieSettings,
    admin_csrf_dependency,
    require_authenticated,
)
from gitferry.plan_api import _json_body
from gitferry.transport_trust import (
    TransportTrust,
    TransportTrustBusy,
    TransportTrustError,
)


def _admin_read(settings: AuthCookieSettings) -> Callable[[Request], None]:
    def dependency(request: Request) -> None:
        if not require_authenticated(request, settings).is_admin:
            raise AuthBoundaryError(403, "admin_required", "Administrator access required")

    return dependency


def _trust(request: Request) -> TransportTrust:
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is not None:
        return TransportTrust(runtime.store)
    auth = getattr(request.app.state, "auth", None)
    if auth is not None:
        return TransportTrust(auth.state)
    raise AuthBoundaryError(503, "state_unavailable", "Local state is unavailable")


def _body_fields(body: dict[str, Any], fields: set[str]) -> None:
    if set(body) != fields:
        raise AuthBoundaryError(400, "invalid_request", "Invalid transport trust request")


def _purpose(body: dict[str, Any]) -> str:
    purpose = body.get("purpose")
    if not isinstance(purpose, str) or purpose not in {"provision", "return"}:
        raise AuthBoundaryError(400, "invalid_request", "Invalid transport trust purpose")
    return purpose


def _error(error: Exception) -> AuthBoundaryError:
    if isinstance(error, TransportTrustBusy):
        return AuthBoundaryError(409, "writer_busy", "A local write is in progress")
    if isinstance(error, (TransportTrustError, ValueError)):
        return AuthBoundaryError(409, "trust_conflict", "Transport trust decision conflicts")
    if isinstance(error, (sqlite3.Error, OSError)):
        return AuthBoundaryError(503, "state_unavailable", "Local state is unavailable")
    return AuthBoundaryError(500, "trust_failed", "Transport trust could not be updated")


def create_transport_trust_router(settings: AuthCookieSettings) -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/transport-trust",
        tags=["transport trust"],
        dependencies=[Depends(_admin_read(settings))],
    )
    write = [Depends(admin_csrf_dependency(settings))]

    @router.get("")
    def listing(request: Request) -> dict[str, Any]:
        return _trust(request).public_snapshot()

    @router.post("/signers", dependencies=write)
    async def approve_signer(request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        _body_fields(body, {"purpose", "public_key"})
        purpose = _purpose(body)
        encoded = body.get("public_key")
        if not isinstance(encoded, str):
            raise AuthBoundaryError(400, "invalid_request", "Invalid transport signer key")
        try:
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) != 32:
                raise ValueError
            public_key = Ed25519PublicKey.from_public_bytes(raw)
        except (ValueError, binascii.Error):
            raise AuthBoundaryError(
                400, "invalid_request", "Invalid transport signer key"
            ) from None
        trust = _trust(request)
        try:
            trust.trust_signer(public_key, purpose)
            return trust.public_snapshot()
        except Exception as error:
            raise _error(error) from None

    @router.post("/signers/{key_id}/revoke", dependencies=write)
    async def revoke_signer(key_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        _body_fields(body, {"purpose"})
        try:
            trust = _trust(request)
            trust.revoke_signer(key_id, _purpose(body))
            return trust.public_snapshot()
        except AuthBoundaryError:
            raise
        except Exception as error:
            raise _error(error) from None

    @router.post("/legacy", dependencies=write)
    async def approve_legacy(request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        _body_fields(body, {"archive_sha256", "purpose"})
        archive_sha256 = body.get("archive_sha256")
        if not isinstance(archive_sha256, str):
            raise AuthBoundaryError(400, "invalid_request", "Invalid legacy archive digest")
        try:
            trust = _trust(request)
            trust.approve_legacy(archive_sha256, _purpose(body))
            return trust.public_snapshot()
        except AuthBoundaryError:
            raise
        except Exception as error:
            raise _error(error) from None

    return router
