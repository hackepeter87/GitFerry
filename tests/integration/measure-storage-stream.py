#!/usr/bin/env python3
"""Measure bounded signed package upload storage use with synthetic Git bundles.

This is a local capacity probe. It does not connect to Gitea or exercise a
repository migration. Allocation figures are allocated filesystem blocks
(st_blocks * 512), sampled by the coordinator while a fresh verifier process
streams each archive. Very short lived allocations can fall between samples.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import random
import resource
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend" / "src"))
sys.path.insert(0, str(ROOT / "backend" / "tests"))

# Integration scripts load the repository package without installation.
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from gitferry import package_archive  # noqa: E402
from gitferry.application_package import inspect_package, write_package  # noqa: E402
from gitferry.package_archive import write_package_archive  # noqa: E402
from gitferry.package_uploads import PackageUploads  # noqa: E402
from gitferry.runtime import RuntimePaths  # noqa: E402
from gitferry.state_store import StateStore  # noqa: E402
from gitferry.transport_trust import TransportTrust  # noqa: E402
from test_application_package import selection  # type: ignore[import-not-found]  # noqa: E402

CHUNK_SIZE = 1024 * 1024
SIZES_MIB = (8, 256)
GIT = shutil.which("git") or "/usr/bin/git"


def _git(repo: Path, *args: str) -> None:
    subprocess.run([GIT, "-C", str(repo), *args], check=True, stdout=subprocess.DEVNULL)


def _allocated_bytes(path: Path) -> int:
    try:
        metadata = path.lstat()
        total = metadata.st_blocks * 512
        if stat.S_ISDIR(metadata.st_mode):
            total += sum(_allocated_bytes(child) for child in path.iterdir())
    except FileNotFoundError:
        # The isolated verifier may rename or unlink a part during this sample.
        return 0
    return total


def _extraction_temp_bytes(root: Path) -> int:
    return sum(_allocated_bytes(path) for path in root.glob(".gitferry-extract-*"))


def prepare(base: Path, size_mib: int) -> None:
    repo = base / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "synthetic@example.invalid")
    _git(repo, "config", "user.name", "Synthetic Fixture")
    _git(repo, "config", "core.compression", "0")
    # Seeded bytes are repeatable and intentionally incompressible enough to
    # keep the Git bundle near the requested data size.
    fixture_rng = random.Random(280256 + size_mib)  # noqa: S311
    with (repo / "payload.bin").open("wb") as stream:
        for _ in range(size_mib):
            stream.write(fixture_rng.randbytes(CHUNK_SIZE))
    _git(repo, "add", "payload.bin")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "Synthetic storage probe")

    source = base / "source"
    bundles = source / "bundles"
    bundles.mkdir(parents=True)
    bundle = bundles / "selected.bundle"
    _git(repo, "bundle", "create", str(bundle), "main")
    with bundle.open("rb") as stream:
        bundle_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    document = selection()
    document["repositories"][0]["bundle"] = {
        "path": "bundles/selected.bundle",
        "sha256": bundle_digest,
        "size": bundle.stat().st_size,
    }
    write_package(source, document)
    key = Ed25519PrivateKey.generate()
    archive = base / "transport.zip"
    write_package_archive(source, archive, signing_key=key)
    TransportTrust(StateStore(base / "state.sqlite3")).trust_signer(key.public_key(), "provision")


def verify(base: Path, size_mib: int) -> dict[str, Any]:
    paths = RuntimePaths(base / "state.sqlite3", base / "received", base / "work")
    paths.package_directory.mkdir(mode=0o700)
    paths.work_directory.mkdir(mode=0o700)
    uploads = PackageUploads(StateStore(paths.state_database), paths, require_trust=True)
    archive = base / "transport.zip"
    archive_size = archive.stat().st_size
    temp_peak = 0
    extract_member = package_archive._extract_member

    def measured_extract(*args: Any, **kwargs: Any) -> None:
        nonlocal temp_peak
        extract_member(*args, **kwargs)
        temp_peak = max(temp_peak, _allocated_bytes(args[3]))

    package_archive._extract_member = measured_extract
    started = time.monotonic()
    with uploads.receiving("synthetic-upload", archive_size) as sink, archive.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            sink.write(chunk)
        result = sink.finish()

    if result["status"] != "ready" or result["summary"]["transport_trust"]["status"] != "signed":
        raise RuntimeError("managed signed upload did not reach ready state")
    bundle = paths.package_directory / "synthetic-upload" / "bundles" / "selected.bundle"
    artifact = inspect_package(paths.package_directory / "synthetic-upload")
    declared = artifact.document["repositories"][0]["bundle"]
    with bundle.open("rb") as stream:
        actual_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual_digest != declared["sha256"] or bundle.stat().st_size != declared["size"]:
        raise RuntimeError("stored Git bundle does not match its declared exact digest")
    subprocess.run([GIT, "bundle", "verify", str(bundle)], check=True, capture_output=True)

    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {
        "requested_payload_mib": size_mib,
        "archive_bytes": archive_size,
        "archive_sha256": result["archive_sha256"],
        "bundle_bytes": bundle.stat().st_size,
        "bundle_sha256": actual_digest,
        "upload_status": result["status"],
        "transport_trust": result["summary"]["transport_trust"]["status"],
        "managed_upload_and_verification_seconds": round(time.monotonic() - started, 3),
        "verifier_peak_rss_bytes": usage if sys.platform == "darwin" else usage * 1024,
        "extraction_temporary_allocated_bytes_peak": temp_peak,
    }


def _run_verifier(base: Path, size_mib: int) -> tuple[dict[str, Any], dict[str, int]]:
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "verify", str(base), str(size_mib)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    work = base / "work"
    received = base / "received"
    peaks = {
        "work_allocated_bytes_peak": 0,
        "received_allocated_bytes_peak": 0,
        "extraction_temporary_allocated_bytes_peak": 0,
    }
    while process.poll() is None:
        peaks["work_allocated_bytes_peak"] = max(
            peaks["work_allocated_bytes_peak"], _allocated_bytes(work)
        )
        peaks["received_allocated_bytes_peak"] = max(
            peaks["received_allocated_bytes_peak"], _allocated_bytes(received)
        )
        peaks["extraction_temporary_allocated_bytes_peak"] = max(
            peaks["extraction_temporary_allocated_bytes_peak"], _extraction_temp_bytes(received)
        )
        time.sleep(0.01)
    stdout, stderr = process.communicate()
    if process.returncode:
        raise RuntimeError(f"fresh verifier failed: {stderr.strip() or stdout.strip()}")
    peaks["work_allocated_bytes_peak"] = max(
        peaks["work_allocated_bytes_peak"], _allocated_bytes(work)
    )
    peaks["received_allocated_bytes_peak"] = max(
        peaks["received_allocated_bytes_peak"], _allocated_bytes(received)
    )
    peaks["extraction_temporary_allocated_bytes_peak"] = max(
        peaks["extraction_temporary_allocated_bytes_peak"], _extraction_temp_bytes(received)
    )
    return json.loads(stdout), peaks


def run(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    results = []
    for size_mib in SIZES_MIB:
        base = output / f"case-{size_mib}mib"
        base.mkdir(mode=0o700)
        prepare(base, size_mib)
        archive = base / "transport.zip"
        archive_allocated = _allocated_bytes(archive)
        verification, peaks = _run_verifier(base, size_mib)
        final_package = base / "received" / "synthetic-upload"
        results.append(
            {
                **verification,
                "archive_allocated_bytes_before_upload": archive_allocated,
                "extracted_final_allocated_bytes": _allocated_bytes(final_package),
                "work_allocated_bytes_peak": peaks["work_allocated_bytes_peak"],
                "received_allocated_bytes_peak": peaks["received_allocated_bytes_peak"],
                "extraction_temporary_allocated_bytes_peak": verification[
                    "extraction_temporary_allocated_bytes_peak"
                ],
                "verifier_processes": 1,
            }
        )
    evidence = {
        "schema": "gitferry.storage-stream-measurement.v1",
        "source_commit": subprocess.check_output(
            [GIT, "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "platform": {"os": platform.system(), "architecture": platform.machine()},
        "synthetic_only": True,
        "gitea_integration": False,
        "allocation_unit": "bytes (st_blocks * 512)",
        "sampling_interval_ms": 10,
        "limitations": [
            "Extraction temporary bytes are sampled directly; allocations shorter than the "
            "sampling interval may be missed.",
            "RSS is the verifier process peak and excludes coordinator and Git subprocess peaks.",
            "Results describe this host filesystem and are not universal capacity guarantees.",
        ],
        "cases": results,
    }
    evidence_path = output / "storage-stream-evidence.json"
    evidence_path.write_text(
        json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps({"evidence_file": evidence_path.name, "cases": results}, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "verify"))
    parser.add_argument(
        "path", type=Path, help="local synthetic case directory or output directory"
    )
    parser.add_argument("size_mib", type=int, nargs="?", choices=SIZES_MIB)
    args = parser.parse_args()
    if args.command == "run":
        if args.size_mib is not None:
            parser.error("run does not accept a payload size")
        run(args.path)
    else:
        if args.size_mib is None:
            parser.error("verify requires a payload size")
        print(json.dumps(verify(args.path, args.size_mib), sort_keys=True))


if __name__ == "__main__":
    main()
