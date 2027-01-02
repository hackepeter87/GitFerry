"""Local operator CLI for durable source exports."""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from gitferry.connection_probe import ConnectionUnavailable
from gitferry.connection_profiles import ProfileConflict
from gitferry.gitea_provisioning import ProvisioningTargetConflict
from gitferry.runtime import RuntimePaths, RuntimeStorageError, validate_data_mount
from gitferry.source_export_jobs import SourceExportJobs
from gitferry.source_exports import (
    GiteaBundleError,
    SourceExportConflict,
    SourceExports,
    SourceSnapshotError,
)
from gitferry.state_store import StateStore, StateStoreError
from gitferry.storage_capacity import (
    CapacityPreflightError,
    CapacityShortfallError,
    get_transfer_storage_limit,
    preflight_capacity,
)


def configure(parser: argparse.ArgumentParser, database_default: str | None) -> None:
    actions = parser.add_subparsers(dest="export_action", required=True)

    def database(action: argparse.ArgumentParser) -> None:
        action.add_argument(
            "--database", type=Path, default=database_default, required=database_default is None
        )

    prepare = actions.add_parser("prepare")
    database(prepare)
    prepare.add_argument(
        "--source-instance", "--source-instance-key", dest="source_instance_key", required=True
    )
    prepare.add_argument(
        "--source-revision",
        "--source-profile-revision",
        dest="source_profile_revision",
        required=True,
        type=int,
    )
    prepare.add_argument(
        "--recipient-instance",
        "--recipient-instance-key",
        dest="recipient_instance_key",
        required=True,
    )
    prepare.add_argument(
        "--repository",
        "--scope",
        dest="repositories",
        action="append",
        required=True,
        metavar="SCOPE=NATIVE_ID",
        help="Selected repository and its native ID; repeat for each repository",
    )
    prepare.add_argument("--include-metadata", action="store_true")
    prepare.add_argument("--include-members", action="store_true")
    prepare.add_argument("--mode", choices=("first-import", "return"), default="first-import")
    prepare.add_argument("--forward-package-id")
    prepare.add_argument("--forward-package-digest")
    prepare.add_argument("--export-id")
    prepare.add_argument("--inventory-id")
    prepare.add_argument("--inventory-digest")

    list_action = actions.add_parser("list")
    database(list_action)
    show = actions.add_parser("show")
    database(show)
    show.add_argument("--export-id", required=True)
    run = actions.add_parser("run")
    database(run)
    run.add_argument("--export-id", required=True)
    for action in ("cancel", "resume"):
        command = actions.add_parser(action)
        database(command)
        command.add_argument("--export-id", required=True)


def _paths(database: Path) -> RuntimePaths:
    paths = replace(RuntimePaths.from_environment(), state_database=database)
    validate_data_mount(paths)
    if not paths.package_directory.is_dir() or not paths.work_directory.is_dir():
        raise ValueError("local package and work directories must already exist")
    return paths


def _selection(value: str) -> dict[str, str]:
    """Parse ``scope=native-id`` while preserving native IDs as strings."""
    scope, separator, native_id = value.rpartition("=")
    if not separator or not scope or not native_id:
        raise ValueError("repository scope must be written as scope=native-id")
    return {"repository": scope, "global_id": native_id}


def execute(args: argparse.Namespace) -> int:
    try:
        paths = _paths(args.database)
        action = args.export_action
        if action in ("cancel", "resume"):
            if paths.state_database.is_symlink() or not paths.state_database.is_file():
                raise RuntimeStorageError("existing local state database required")
            jobs = SourceExportJobs(StateStore(args.database), paths, require_signing=True)
            job = jobs.cancel(args.export_id) if action == "cancel" else jobs.queue(args.export_id)
            print(json.dumps(job, sort_keys=True))
            return 0
        enforce_capacity = paths.data_mount is not None or get_transfer_storage_limit() is not None
        service = SourceExports(
            StateStore(args.database),
            paths,
            require_transport_trust=True,
            capacity_check=preflight_capacity if enforce_capacity else None,
        )
        result: dict[str, Any] | list[dict[str, Any]]
        if action == "prepare":
            if args.mode == "return":
                if args.include_members:
                    raise ValueError("return exports do not support members")
                if args.inventory_id is not None or args.inventory_digest is not None:
                    raise ValueError("return exports do not use inventory bindings")
                if args.forward_package_id is None or args.forward_package_digest is None:
                    raise ValueError("return exports require a forward package ID and digest")
            elif args.forward_package_id is not None or args.forward_package_digest is not None:
                raise ValueError("forward package references require return mode")
            request: dict[str, Any] = {
                "version": ((6 if args.include_metadata else 5) if args.mode == "return" else 1),
                "mode": args.mode,
                "source_instance_key": args.source_instance_key,
                "source_profile_revision": args.source_profile_revision,
                "recipient_instance_key": args.recipient_instance_key,
                "repositories": [_selection(value) for value in args.repositories],
                "include_metadata": args.include_metadata,
                "include_members": False if args.mode == "return" else args.include_members,
            }
            if args.mode == "return":
                request.update(
                    forward_package_id=args.forward_package_id,
                    forward_package_digest=args.forward_package_digest,
                )
            if args.inventory_id is not None or args.inventory_digest is not None:
                request.update(
                    version=2,
                    inventory_id=args.inventory_id,
                    inventory_digest=args.inventory_digest,
                )
            result = service.prepare(request, export_id=args.export_id)
        elif action == "list":
            result = service.list()
        elif action == "show":
            result = service.get(args.export_id)
        elif action == "run":
            result = service.run(args.export_id)
        else:
            raise ValueError("Unknown source export command")
        print(json.dumps(result, sort_keys=True))
        if action == "run" and isinstance(result, dict) and result["status"] != "captured":
            return 2
        return 0
    except (
        ValueError,
        KeyError,
        SourceExportConflict,
        ProfileConflict,
        ProvisioningTargetConflict,
    ):
        print(
            json.dumps(
                {"status": "failed", "error": "Source export selection is invalid or unavailable"},
                sort_keys=True,
            )
        )
        return 2
    except (SourceSnapshotError, GiteaBundleError):
        print(
            json.dumps(
                {"status": "failed", "error": "Source export execution failed"},
                sort_keys=True,
            )
        )
        return 2
    except CapacityShortfallError as error:
        print(json.dumps({"status": "failed", "error": str(error)}, sort_keys=True))
        return 2
    except (
        OSError,
        StateStoreError,
        ConnectionUnavailable,
        RuntimeStorageError,
        CapacityPreflightError,
    ):
        print(
            json.dumps(
                {"status": "failed", "error": "Local source export state unavailable"},
                sort_keys=True,
            )
        )
        return 2


__all__ = ["configure", "execute"]
