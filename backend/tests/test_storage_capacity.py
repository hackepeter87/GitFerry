from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import gitferry.storage_capacity as capacity
import pytest
from gitferry.storage_capacity import (
    DEFAULT_SAFETY_MARGIN_BYTES,
    CapacityDemand,
    CapacityPreflightError,
    preflight_capacity,
)


def _directory(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _statvfs(available: int, *, flags: int = 0, inodes: int | None = None) -> SimpleNamespace:
    values = {"f_bavail": available, "f_frsize": 1, "f_flag": flags}
    if inodes is not None:
        values["f_favail"] = inodes
        values["f_files"] = 100
    return SimpleNamespace(**values)


def _mock_roots(
    monkeypatch: pytest.MonkeyPatch,
    devices: dict[Path, int],
    available_by_path: dict[Path, int],
    *,
    flags_by_path: dict[Path, int] | None = None,
) -> None:
    flags_by_path = flags_by_path or {}

    def existing(path: Path, _description: str) -> tuple[Path, SimpleNamespace]:
        resolved = path.resolve()
        return resolved, SimpleNamespace(
            st_uid=os.geteuid(), st_mode=stat.S_IFDIR | 0o700, st_dev=devices[resolved]
        )

    monkeypatch.setattr(capacity, "_existing_directory", existing)
    monkeypatch.setattr(
        os,
        "statvfs",
        lambda path: _statvfs(
            available_by_path[Path(path).resolve()],
            flags=flags_by_path.get(Path(path).resolve(), 0),
        ),
    )


def test_same_device_demands_share_expected_growth_and_uses_conservative_free_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _directory(tmp_path / "private-root")
    staging = _directory(root / "staging")
    archive = _directory(root / "archive")
    devices = {root: 9, staging: 9, archive: 9}
    # statvfs can differ between sampled directories; select the lower observation.
    available = {root: 10_000, staging: 10_000, archive: 8_000}
    _mock_roots(monkeypatch, devices, available)
    report = preflight_capacity(
        [
            CapacityDemand("receive", "upload", staging, 1_000),
            CapacityDemand("receive", "extract", archive, 2_000),
        ],
        managed_roots={"receive": root},
    )

    filesystem = report.filesystems[0]
    assert filesystem.expected_growth_bytes == 3_000
    assert filesystem.safety_margin_bytes == DEFAULT_SAFETY_MARGIN_BYTES
    assert filesystem.requested_bytes == 3_000 + DEFAULT_SAFETY_MARGIN_BYTES
    assert filesystem.available_bytes == 8_000
    assert filesystem.labels == ("receive:extract", "receive:upload")
    assert len(report.filesystems) == 1
    assert not report.fits
    assert "/" not in repr(report)


def test_distinct_devices_and_additional_reservations_remain_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_a = _directory(tmp_path / "root-a")
    root_b = _directory(tmp_path / "root-b")
    child_a = _directory(root_a / "write")
    child_b = _directory(root_b / "write")
    devices = {root_a: 12, child_a: 12, root_b: 24, child_b: 24}
    available = {
        root_a: 500_000_000,
        child_a: 500_000_000,
        root_b: 500_000_000,
        child_b: 500_000_000,
    }
    _mock_roots(monkeypatch, devices, available)
    report = preflight_capacity(
        [
            CapacityDemand("receive", "archive", child_a, 100_000_000),
            CapacityDemand("extract", "staging", child_b, 100_000_000),
        ],
        managed_roots={"receive": root_a, "extract": root_b},
        reserved_bytes_by_device={12: 100_000_000},
    )

    assert len(report.filesystems) == 2
    assert report.filesystems[0].reserved_bytes == 100_000_000
    assert report.filesystems[0].available_bytes == 400_000_000
    assert report.filesystems[1].reserved_bytes == 0
    assert report.fits


def test_margin_uses_ten_percent_when_growth_exceeds_fixed_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _directory(tmp_path / "private-root")
    target = _directory(root / "target")
    _mock_roots(monkeypatch, {root: 5, target: 5}, {root: 10_000_000_000, target: 10_000_000_000})
    report = preflight_capacity(
        [CapacityDemand("receive", "large-archive", target, 4_000_000_000)],
        managed_roots={"receive": root},
    )

    assert report.filesystems[0].safety_margin_bytes == 400_000_000
    assert report.filesystems[0].requested_bytes == 4_400_000_000
    assert report.fits


def test_low_space_reports_shortfall_with_requested_and_available_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _directory(tmp_path / "private-root")
    target = _directory(root / "target")
    _mock_roots(monkeypatch, {root: 5, target: 5}, {root: 1_000, target: 1_000})
    report = preflight_capacity(
        [CapacityDemand("receive", "archive", target, 2_000)],
        managed_roots={"receive": root},
    )

    shortfall = report.shortfalls[0]
    assert shortfall.labels == ("receive:archive",)
    assert shortfall.requested_bytes == 2_000 + DEFAULT_SAFETY_MARGIN_BYTES
    assert shortfall.available_bytes == 1_000
    assert shortfall.shortfall_bytes == shortfall.requested_bytes - 1_000


def test_inode_shortfall_is_reported_when_filesystem_exposes_free_inodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _directory(tmp_path / "private-root")
    target = _directory(root / "target")
    _mock_roots(monkeypatch, {root: 8, target: 8}, {root: 1_000_000_000, target: 1_000_000_000})
    monkeypatch.setattr(os, "statvfs", lambda _path: _statvfs(1_000_000_000, inodes=4))
    report = preflight_capacity(
        [CapacityDemand("receive", "tiny-files", target, 1, inodes=5)],
        managed_roots={"receive": root},
    )
    assert not report.fits
    assert report.shortfalls[0].requested_inodes == 5
    assert report.shortfalls[0].available_inodes == 4
    assert report.shortfalls[0].shortfall_inodes == 1
    assert report.shortfalls[0].shortfall_bytes == 0

    exhausted = _statvfs(1_000_000_000, inodes=0)
    monkeypatch.setattr(os, "statvfs", lambda _path: exhausted)
    assert not preflight_capacity(
        [CapacityDemand("receive", "tiny-files", target, 1, inodes=5)],
        managed_roots={"receive": root},
    ).fits

    exhausted.f_files = 0
    unknown = preflight_capacity(
        [CapacityDemand("receive", "tiny-files", target, 1, inodes=5)],
        managed_roots={"receive": root},
    )
    assert unknown.fits and unknown.filesystems[0].available_inodes is None


def test_read_only_or_lost_volume_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _directory(tmp_path / "private-root")
    target = _directory(root / "target")
    devices = {root: 5, target: 5}
    available = {root: 1_000_000_000, target: 1_000_000_000}
    _mock_roots(
        monkeypatch,
        devices,
        available,
        flags_by_path={root: getattr(os, "ST_RDONLY", 1)},
    )
    with pytest.raises(CapacityPreflightError, match="read-only"):
        preflight_capacity(
            [CapacityDemand("receive", "archive", target, 100)],
            managed_roots={"receive": root},
        )

    monkeypatch.setattr(
        os,
        "statvfs",
        lambda _path: (_ for _ in ()).throw(OSError("volume lost")),
    )
    with pytest.raises(CapacityPreflightError, match="capacity is unavailable"):
        preflight_capacity(
            [CapacityDemand("receive", "archive", target, 100)],
            managed_roots={"receive": root},
        )


def test_missing_public_or_escaping_roots_and_invalid_labels_fail_without_creation(
    tmp_path: Path,
) -> None:
    root = _directory(tmp_path / "private-root")
    outside = _directory(tmp_path / "outside")
    missing = tmp_path / "must-not-be-created"
    with pytest.raises(CapacityPreflightError, match="unavailable"):
        preflight_capacity(
            [CapacityDemand("receive", "archive", missing, 1)],
            managed_roots={"receive": missing},
        )
    with pytest.raises(CapacityPreflightError, match="outside"):
        preflight_capacity(
            [CapacityDemand("receive", "archive", outside, 1)],
            managed_roots={"receive": root},
        )
    with pytest.raises(CapacityPreflightError, match="label"):
        preflight_capacity(
            [CapacityDemand("receive", "../private-root", root, 1)],
            managed_roots={"receive": root},
        )
    assert not missing.exists()
