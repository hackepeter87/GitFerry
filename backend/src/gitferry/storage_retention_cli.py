"""Local operator command over the same upload retention policy as the API."""

from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

from gitferry.operations import ExecutorBusy
from gitferry.package_uploads import PackageUploads
from gitferry.runtime import RuntimePaths, RuntimeStorageError, validate_data_mount
from gitferry.state_store import StateStore, StateStoreError
from gitferry.storage_retention import StorageRetention


def configure(parser: argparse.ArgumentParser, database_default: str | None) -> None:
    actions = parser.add_subparsers(dest="storage_action", required=True)
    for name in ("cleanup-expired-uploads", "release-ready-archive"):
        action = actions.add_parser(name)
        action.add_argument(
            "--database", type=Path, default=database_default, required=database_default is None
        )
        action.add_argument("--confirm", action="store_true", required=True)
        if name == "release-ready-archive":
            action.add_argument("--upload-id", required=True)


def execute(args: argparse.Namespace) -> int:
    paths = replace(RuntimePaths.from_environment(), state_database=Path(args.database).absolute())
    try:
        validate_data_mount(paths)
        if paths.state_database.is_symlink() or not paths.state_database.is_file():
            raise RuntimeStorageError("existing local state database required")
        uploads = PackageUploads(StateStore(paths.state_database), paths, require_trust=True)
        retention = StorageRetention(uploads)
        if args.storage_action == "release-ready-archive":
            report = retention.release_ready_archive(args.upload_id)
        else:
            report = retention.cleanup_expired_incomplete_uploads()
    except ExecutorBusy:
        print(json.dumps({"status": "blocked", "reason": "executor_busy"}, sort_keys=True))
        return 2
    except (OSError, sqlite3.Error, RuntimeStorageError, StateStoreError, ValueError):
        print(json.dumps({"status": "failed", "reason": "storage_unavailable"}, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 2 if report.get("failures") or report.get("status") == "blocked" else 0
