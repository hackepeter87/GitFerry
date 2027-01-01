"""Authenticated controls for safe local upload staging cleanup."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request

from gitferry.auth_api import (
    AuthBoundaryError,
    AuthCookieSettings,
    admin_csrf_dependency,
    require_authenticated,
)
from gitferry.operations import ExecutorBusy
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimeStorageError, validate_data_mount
from gitferry.state_store import StateStoreError
from gitferry.storage_capacity import (
    DEFAULT_SAFETY_MARGIN_BYTES,
    DEFAULT_SAFETY_MARGIN_PERCENT,
    storage_usage,
)
from gitferry.storage_retention import StorageRetention


def create_storage_retention_router(settings: AuthCookieSettings) -> APIRouter:
    router = APIRouter(prefix="/api/v1/storage/retention")

    def service(request: Request) -> PackageUploads:
        uploads = getattr(request.app.state, "package_uploads", None)
        if not isinstance(uploads, PackageUploads):
            raise AuthBoundaryError(503, "state_unavailable", "Local storage is unavailable")
        return uploads

    @router.get("/status")
    def status(request: Request) -> dict[str, Any]:
        if not require_authenticated(request, settings).is_admin:
            raise AuthBoundaryError(403, "admin_required", "Administrator access required")
        uploads = service(request)
        paths = uploads.paths
        try:
            validate_data_mount(paths)
            usage = storage_usage(
                {
                    "packages": paths.package_directory,
                    "state": paths.state_database.parent,
                    "work": paths.work_directory,
                }
            )
            with uploads.state.read_connection() as connection:
                retained = connection.execute(
                    "SELECT COUNT(*) FROM transport_archive_evidence"
                ).fetchone()[0]
            return {
                "filesystems": usage,
                "isolated_data_mount": paths.data_mount is not None,
                "maximum_upload_bytes": uploads.max_bytes,
                "minimum_reserve_bytes": DEFAULT_SAFETY_MARGIN_BYTES,
                "reserve_percent": DEFAULT_SAFETY_MARGIN_PERCENT,
                "archive_evidence_records": retained,
            }
        except (OSError, sqlite3.Error, RuntimeStorageError, StateStoreError, ValueError) as exc:
            raise AuthBoundaryError(
                503, "storage_unavailable", "Local storage is unavailable"
            ) from exc

    @router.post("/cleanup", dependencies=[Depends(admin_csrf_dependency(settings))])
    def cleanup(request: Request) -> dict[str, Any]:
        uploads = service(request)
        try:
            return StorageRetention(uploads).cleanup_expired_incomplete_uploads()
        except ExecutorBusy as exc:
            raise AuthBoundaryError(
                409, "executor_busy", "Another operation is active. Retry cleanup later."
            ) from exc
        except (OSError, sqlite3.Error, RuntimeStorageError, StateStoreError, ValueError) as exc:
            raise AuthBoundaryError(
                503, "storage_unavailable", "Local storage is unavailable"
            ) from exc

    return router
