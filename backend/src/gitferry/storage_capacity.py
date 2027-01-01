"""Deterministic, read-only capacity preflight for managed storage roots."""

from __future__ import annotations

import os
import re
import stat
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

MAX_CAPACITY_BYTES = (1 << 63) - 1
DEFAULT_SAFETY_MARGIN_BYTES = 256 * 1024 * 1024
DEFAULT_SAFETY_MARGIN_PERCENT = 10
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_TRANSFER_STORAGE_LIMIT_ENV = "GITFERRY_TRANSFER_STORAGE_MAX_BYTES"


class CapacityPreflightError(ValueError):
    """Capacity inputs or trusted managed storage roots are invalid."""


class CapacityShortfallError(RuntimeError):
    """A preflight report shows that an operation cannot fit its requested volumes."""

    def __init__(self, report: CapacityReport) -> None:
        self.report = report
        super().__init__(capacity_shortfall_message(report))


@dataclass(frozen=True)
class CapacityDemand:
    """Expected temporary or retained growth at one managed runtime path."""

    stage: str
    label: str
    path: Path
    bytes: int
    inodes: int = 0


@dataclass(frozen=True)
class CapacityShortfall:
    """A label-only summary of one volume whose reserve cannot be met."""

    volume: str
    labels: tuple[str, ...]
    requested_bytes: int
    available_bytes: int
    shortfall_bytes: int
    requested_inodes: int = 0
    available_inodes: int | None = None
    shortfall_inodes: int = 0
    transfer_storage_limit_bytes: int | None = None
    transfer_storage_available_bytes: int | None = None
    transfer_storage_shortfall_bytes: int = 0


@dataclass(frozen=True)
class FilesystemCapacity:
    """Label-only per-volume expected growth and conservative available bytes."""

    volume: str
    labels: tuple[str, ...]
    expected_growth_bytes: int
    safety_margin_bytes: int
    reserved_bytes: int
    requested_bytes: int
    available_bytes: int
    expected_inodes: int = 0
    available_inodes: int | None = None
    transfer_storage_limit_bytes: int | None = None
    transfer_storage_occupied_bytes: int | None = None
    transfer_storage_available_bytes: int | None = None


@dataclass(frozen=True)
class CapacityReport:
    """A read-only capacity estimate; paths and host device ids are omitted."""

    filesystems: tuple[FilesystemCapacity, ...]
    shortfalls: tuple[CapacityShortfall, ...]

    @property
    def fits(self) -> bool:
        return not self.shortfalls


CapacityCheck = Callable[[Sequence[CapacityDemand], Mapping[str, Path]], CapacityReport]


class StorageUsage(TypedDict):
    roles: list[str]
    capacity_bytes: int
    occupied_bytes: int
    available_bytes: int


def get_transfer_storage_limit() -> int | None:
    """Return the optional administrator transfer filesystem occupancy limit in bytes."""
    raw = os.environ.get(_TRANSFER_STORAGE_LIMIT_ENV)
    if raw is None:
        return None
    if not raw or not raw.isascii() or not raw.isdecimal():
        raise CapacityPreflightError("transfer storage byte limit is invalid")
    try:
        return _bounded_int(int(raw, 10), "transfer storage byte limit")
    except CapacityPreflightError:
        raise CapacityPreflightError("transfer storage byte limit is invalid") from None


def storage_usage(managed_roots: Mapping[str, Path]) -> list[StorageUsage]:
    """Return filesystem capacity without exposing host paths or device IDs."""
    volumes: dict[int, StorageUsage] = {}
    for role, root in sorted(managed_roots.items()):
        _validate_name(role, "managed root role")
        path = _private_directory(root, "managed storage root")
        try:
            device = path.stat().st_dev
            values = os.statvfs(path)
        except OSError as error:
            raise CapacityPreflightError("storage volume capacity is unavailable") from error
        previous = volumes.get(device)
        roles = [*previous["roles"], role] if previous is not None else [role]
        available = _bounded_int(values.f_bavail * values.f_frsize, "available bytes")
        if previous is not None and previous["available_bytes"] <= available:
            previous["roles"] = roles
            continue
        volumes[device] = {
            "roles": roles,
            "capacity_bytes": _bounded_int(values.f_blocks * values.f_frsize, "volume bytes"),
            "occupied_bytes": _bounded_int(
                (values.f_blocks - values.f_bfree) * values.f_frsize, "occupied bytes"
            ),
            "available_bytes": available,
        }
    return list(volumes.values())


def preflight_capacity(
    demands: Sequence[CapacityDemand],
    managed_roots: Mapping[str, Path],
    reserved_bytes_by_device: Mapping[int, int] | None = None,
) -> CapacityReport:
    """Check bounded growth against conservative free space without mutating paths.

    `managed_roots` is a caller-owned mapping from stage names to already provisioned,
    private directories. Optional reservations are supplied by an existing scheduler or
    quota adapter, keyed by `st_dev`; this function does not persist reservations. The
    result is a snapshot: a scheduler must serialize admission and reserve or recheck
    capacity before starting work, then release its reservation when work ends.
    """
    if not isinstance(demands, Sequence) or isinstance(demands, (str, bytes)) or not demands:
        raise CapacityPreflightError("at least one named capacity demand is required")
    if not isinstance(managed_roots, Mapping) or not managed_roots:
        raise CapacityPreflightError("managed storage roots are required")

    roots: dict[str, Path] = {}
    for stage, root in managed_roots.items():
        _validate_name(stage, "managed root stage")
        if not isinstance(root, Path):
            raise CapacityPreflightError("managed storage roots must be Path values")
        roots[stage] = _private_directory(root, "managed storage root")

    seen: set[tuple[str, str]] = set()
    grouped: dict[int, list[tuple[CapacityDemand, int, int | None, int]]] = defaultdict(list)
    transfer_limit = get_transfer_storage_limit()
    for demand in demands:
        if not isinstance(demand, CapacityDemand):
            raise CapacityPreflightError("capacity demands must use CapacityDemand values")
        _validate_name(demand.stage, "capacity demand stage")
        _validate_name(demand.label, "capacity demand label")
        identity = (demand.stage, demand.label)
        if identity in seen:
            raise CapacityPreflightError("capacity demand labels must be unique per stage")
        seen.add(identity)
        if demand.stage not in roots:
            raise CapacityPreflightError("capacity demand has no supplied managed root")
        _bounded_int(demand.bytes, "capacity demand bytes")
        _bounded_int(demand.inodes, "capacity demand inodes")
        if not isinstance(demand.path, Path):
            raise CapacityPreflightError("capacity demand paths must be Path values")
        path, metadata = _existing_directory(demand.path, "capacity demand path")
        try:
            path.relative_to(roots[demand.stage])
        except ValueError:
            raise CapacityPreflightError(
                "capacity demand path is outside its supplied managed root"
            ) from None
        volume_available, volume_inodes, occupied_bytes = _filesystem_capacity(path)
        grouped[metadata.st_dev].append((demand, volume_available, volume_inodes, occupied_bytes))

    reservations = reserved_bytes_by_device or {}
    if not isinstance(reservations, Mapping):
        raise CapacityPreflightError("device reservations must be a mapping")
    for device, amount in reservations.items():
        _bounded_int(device, "filesystem device id")
        _bounded_int(amount, "reserved bytes")
        if device not in grouped and amount:
            raise CapacityPreflightError("reservation refers to an unrequested filesystem")

    filesystems: list[FilesystemCapacity] = []
    shortfalls: list[CapacityShortfall] = []
    for index, (device, items) in enumerate(sorted(grouped.items()), start=1):
        volume = f"volume-{index}"
        expected = _sum_bounded((item.bytes for item, _, _, _ in items), "expected growth bytes")
        expected_inodes = _sum_bounded(
            (item.inodes for item, _, _, _ in items), "expected growth inodes"
        )
        margin = max(
            DEFAULT_SAFETY_MARGIN_BYTES,
            (expected * DEFAULT_SAFETY_MARGIN_PERCENT + 99) // 100,
        )
        requested = _sum_bounded((expected, margin), "requested bytes")
        raw_available = min(available for _, available, _, _ in items)
        inode_observations = [value for _, _, value, _ in items if value is not None]
        available_inodes = min(inode_observations) if inode_observations else None
        reserved = reservations.get(device, 0)
        available = max(0, raw_available - reserved)
        transfer_device = any(item.stage in {"package", "work"} for item, _, _, _ in items)
        transfer_occupied = (
            max(occupied for _, _, _, occupied in items) if transfer_device else None
        )
        transfer_available = (
            max(0, transfer_limit - transfer_occupied)
            if transfer_device and transfer_limit is not None and transfer_occupied is not None
            else None
        )
        inode_shortfall = (
            max(0, expected_inodes - available_inodes) if available_inodes is not None else 0
        )
        labels = tuple(sorted(f"{item.stage}:{item.label}" for item, _, _, _ in items))
        filesystems.append(
            FilesystemCapacity(
                volume=volume,
                labels=labels,
                expected_growth_bytes=expected,
                safety_margin_bytes=margin,
                reserved_bytes=reserved,
                requested_bytes=requested,
                available_bytes=available,
                expected_inodes=expected_inodes,
                available_inodes=available_inodes,
                transfer_storage_limit_bytes=(transfer_limit if transfer_device else None),
                transfer_storage_occupied_bytes=transfer_occupied,
                transfer_storage_available_bytes=transfer_available,
            )
        )
        transfer_shortfall = (
            max(0, expected - transfer_available) if transfer_available is not None else 0
        )
        if requested > available or inode_shortfall > 0 or transfer_shortfall > 0:
            shortfalls.append(
                CapacityShortfall(
                    volume=volume,
                    labels=labels,
                    requested_bytes=requested,
                    available_bytes=available,
                    shortfall_bytes=max(0, requested - available),
                    requested_inodes=expected_inodes,
                    available_inodes=available_inodes,
                    shortfall_inodes=inode_shortfall,
                    transfer_storage_limit_bytes=(transfer_limit if transfer_device else None),
                    transfer_storage_available_bytes=transfer_available,
                    transfer_storage_shortfall_bytes=transfer_shortfall,
                )
            )
    return CapacityReport(tuple(filesystems), tuple(shortfalls))


def capacity_shortfall_message(report: CapacityReport) -> str:
    """Format bounded, path-free values suitable for an authenticated HTTP error."""
    details = []
    for shortfall in report.shortfalls[:4]:
        labels = ", ".join(shortfall.labels[:4]) or "storage"
        shortages = []
        if shortfall.shortfall_bytes:
            shortages.append(
                f"requested {shortfall.requested_bytes} bytes, "
                f"available {shortfall.available_bytes} bytes, "
                f"shortfall {shortfall.shortfall_bytes} bytes"
            )
        if shortfall.shortfall_inodes:
            shortages.append(
                f"requested {shortfall.requested_inodes} inodes, "
                f"available {shortfall.available_inodes} inodes, "
                f"shortfall {shortfall.shortfall_inodes} inodes"
            )
        if shortfall.transfer_storage_shortfall_bytes:
            shortages.append(
                f"transfer storage budget {shortfall.transfer_storage_limit_bytes} bytes, "
                f"remaining {shortfall.transfer_storage_available_bytes} bytes, "
                f"shortfall {shortfall.transfer_storage_shortfall_bytes} bytes"
            )
        details.append(f"{labels}: " + "; ".join(shortages))
    return ("Insufficient local storage: " + "; ".join(details))[:1000]


def _validate_name(value: object, description: str) -> None:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise CapacityPreflightError(f"invalid {description}")


def _bounded_int(value: object, description: str) -> int:
    if type(value) is not int or value < 0 or value > MAX_CAPACITY_BYTES:
        raise CapacityPreflightError(f"invalid {description}")
    return value


def _sum_bounded(values: Iterable[int], description: str) -> int:
    total = 0
    for value in values:
        if total > MAX_CAPACITY_BYTES - value:
            raise CapacityPreflightError(f"{description} exceeds supported bounds")
        total += value
    return total


def _private_directory(path: Path, description: str) -> Path:
    resolved, metadata = _existing_directory(path, description)
    if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        raise CapacityPreflightError(f"{description} must be privately owned by this runtime")
    if not metadata.st_mode & stat.S_IWUSR or not os.access(resolved, os.W_OK):
        raise CapacityPreflightError(f"{description} is not writable")
    _available_capacity(resolved)
    return resolved


def _existing_directory(path: Path, description: str) -> tuple[Path, os.stat_result]:
    if not isinstance(path, Path):
        raise CapacityPreflightError(f"{description} must be a Path")
    try:
        if path.is_symlink():
            raise CapacityPreflightError(f"{description} must not be a symbolic link")
        resolved = path.resolve(strict=True)
        metadata = resolved.stat()
    except CapacityPreflightError:
        raise
    except OSError as error:
        raise CapacityPreflightError(f"{description} is unavailable") from error
    if not stat.S_ISDIR(metadata.st_mode):
        raise CapacityPreflightError(f"{description} must be an existing directory")
    return resolved, metadata


def _available_capacity(path: Path) -> tuple[int, int | None]:
    available, inodes, _ = _filesystem_capacity(path)
    return available, inodes


def _filesystem_capacity(path: Path) -> tuple[int, int | None, int]:
    try:
        values = os.statvfs(path)
    except OSError as error:
        raise CapacityPreflightError("storage volume capacity is unavailable") from error
    readonly_flag = getattr(os, "ST_RDONLY", 1)
    if values.f_flag & readonly_flag:
        raise CapacityPreflightError("storage volume is read-only")
    blocks_available = _bounded_int(values.f_bavail, "available filesystem blocks")
    fragment_size = _bounded_int(values.f_frsize, "filesystem fragment size")
    if fragment_size == 0:
        raise CapacityPreflightError("filesystem fragment size is unavailable")
    if blocks_available and fragment_size > MAX_CAPACITY_BYTES // blocks_available:
        raise CapacityPreflightError("available filesystem bytes exceed supported bounds")
    total_inodes = getattr(values, "f_files", None)
    free_inodes_value = getattr(values, "f_favail", None)
    free_inodes = (
        free_inodes_value
        if type(total_inodes) is int
        and total_inodes > 0
        and type(free_inodes_value) is int
        and 0 <= free_inodes_value <= min(total_inodes, MAX_CAPACITY_BYTES)
        else None
    )
    total_blocks = _bounded_int(values.f_blocks, "filesystem blocks")
    free_blocks = _bounded_int(values.f_bfree, "free filesystem blocks")
    if free_blocks > total_blocks:
        raise CapacityPreflightError("filesystem block usage is unavailable")
    occupied_blocks = total_blocks - free_blocks
    if occupied_blocks and fragment_size > MAX_CAPACITY_BYTES // occupied_blocks:
        raise CapacityPreflightError("occupied filesystem bytes exceed supported bounds")
    return blocks_available * fragment_size, free_inodes, occupied_blocks * fragment_size
