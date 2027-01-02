"""Explicit, local backup and restore command handlers."""

from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

from gitferry.recovery import create_backup, restore_backup
from gitferry.recovery_hold import (
    activate_restored_runtime,
    restore_is_held,
)
from gitferry.runtime import RuntimePaths, _validate_existing_database


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="recovery_command", required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("--output", type=Path, required=True)
    backup.add_argument("--database", type=Path)
    backup.add_argument("--confirm", action="store_true")
    restore = commands.add_parser("restore")
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--output", type=Path, required=True)
    restore.add_argument("--confirm", action="store_true")
    activate = commands.add_parser("activate")
    activate.add_argument("--database", type=Path, required=True)
    activate.add_argument("--confirm", action="store_true")
    status = commands.add_parser("status")
    status.add_argument("--database", type=Path, required=True)


def execute(args: argparse.Namespace) -> int:
    command = args.recovery_command
    if command != "status" and not args.confirm:
        return _failure()
    try:
        if command == "backup":
            paths = RuntimePaths.from_environment()
            if args.database is not None:
                paths = replace(paths, state_database=args.database)
            result = create_backup(paths, args.output)
            _result(_safe_report(result))
        elif command == "restore":
            result = restore_backup(args.backup, args.output)
            _result(_safe_report(result))
        elif command == "activate":
            activate_restored_runtime(args.database)
            _result({"status": "activated"})
        else:
            _validate_existing_database(args.database)
            _result({"status": "ok", "restoreHeld": restore_is_held(args.database)})
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return _failure()


def _safe_report(value: Any) -> dict[str, object]:
    if not isinstance(value, dict):
        return {"status": "failed", "error": "recovery operation failed"}
    allowed = {
        "status",
        "backup_id",
        "source_schema",
        "database_schema",
        "files",
        "bytes",
        "operation_counts",
        "external_prerequisites",
        "activation_required",
    }
    return {key: value[key] for key in allowed if key in value}


def _result(payload: dict[str, object]) -> None:
    print(json.dumps(payload, sort_keys=True))


def _failure() -> int:
    _result({"status": "failed", "error": "recovery operation failed"})
    return 2
