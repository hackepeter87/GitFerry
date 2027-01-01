#!/usr/bin/env python3
"""Resolve mutable container candidates and inspect only immutable references."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*:[A-Za-z0-9][A-Za-z0-9._-]*$")
PACKAGE_PREFIXES = (
    "busybox",
    "ca-certificates",
    "git",
    "libc6",
    "libcrypto",
    "libsqlite",
    "libssl",
    "musl",
    "nodejs",
    "openjdk",
    "openssl",
    "python3",
    "sqlite",
)
MAX_SCAN_REPORT_BYTES = 64 * 1024 * 1024

PROBE_SCRIPT = r"""
set -eu
if [ -r /etc/os-release ]; then
  . /etc/os-release
  printf 'os_id=%s\n' "${ID:-unknown}"
  printf 'os_version=%s\n' "${VERSION_ID:-unknown}"
else
  printf 'os_id=unknown\n'
  printf 'os_version=unknown\n'
fi
if command -v bun >/dev/null 2>&1; then
  bun_version=$(bun --version)
  bun_revision=$(bun --revision)
  printf 'bun=%s\nbun_revision=%s\n' "$bun_version" "$bun_revision"
else
  printf 'bun=not-installed\nbun_revision=not-installed\n'
fi
# Some Bun images expose a Node compatibility alias, not a Node executable.
node_version=not-installed
node_openssl=not-installed
if command -v node >/dev/null 2>&1; then
  node_bun_alias=$(node -p 'process.versions.bun || ""')
  if [ -z "$node_bun_alias" ]; then
    node_version=$(node --version)
    node_openssl=$(node -p 'process.versions.openssl')
  fi
fi
printf 'node=%s\nnode_openssl=%s\n' "$node_version" "$node_openssl"
if command -v python >/dev/null 2>&1; then
  python_version=$(python --version 2>&1)
  python_openssl=$(python -c 'import ssl; print(ssl.OPENSSL_VERSION)')
  python_sqlite=$(python -c 'import sqlite3; print(sqlite3.sqlite_version)')
  printf 'python=%s\npython_openssl=%s\npython_sqlite=%s\n' \
    "$python_version" "$python_openssl" "$python_sqlite"
else
  printf 'python=not-installed\n'
  printf 'python_openssl=not-installed\n'
  printf 'python_sqlite=not-installed\n'
fi
if command -v git >/dev/null 2>&1; then
  git_version=$(git --version)
  printf 'git=%s\n' "$git_version"
else
  printf 'git=not-installed\n'
fi
if command -v java >/dev/null 2>&1; then
  java_version=$(java -version 2>&1)
  printf 'java=%s\n' "$java_version" | sed -n '1p'
else
  printf 'java=not-installed\n'
fi
if command -v openssl >/dev/null 2>&1; then
  openssl_version=$(openssl version)
  printf 'openssl_cli=%s\n' "$openssl_version"
else
  printf 'openssl_cli=not-installed\n'
fi
if [ "${ID:-}" = alpine ]; then
  printf 'glibc=not-installed\n'
elif command -v getconf >/dev/null 2>&1; then
  printf 'glibc=%s\n' "$(getconf GNU_LIBC_VERSION 2>/dev/null || printf unknown)"
else
  printf 'glibc=unknown\n'
fi
printf '%s\n' '__PACKAGES_BEGIN__'
if command -v dpkg-query >/dev/null 2>&1; then
  dpkg-query -W -f='${binary:Package}\t${Version}\n'
elif command -v apk >/dev/null 2>&1; then
  packages=$(apk list --installed --manifest)
  printf '%s\n' "$packages" | awk '{ print $1 "\t" $2 }'
fi
printf '%s\n' '__PACKAGES_END__'
""".strip()


class VerificationError(RuntimeError):
    """Raised when immutable candidate verification cannot be completed."""


def run(command: list[str], *, capture: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - argv is fixed or validated; no shell is used
            command,
            check=True,
            text=True,
            capture_output=capture,
        )
    except FileNotFoundError as exc:
        raise VerificationError(f"required command is unavailable: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "no diagnostic output").strip()
        redacted_command = list(command)
        for index, argument in enumerate(command):
            if argument.endswith(":/cache") or argument.endswith(":/output"):
                host_path, container_path = argument.rsplit(":", 1)
                detail = detail.replace(host_path, "<host-path>")
                redacted_command[index] = f"<host-path>:{container_path}"
        raise VerificationError(f"command failed ({' '.join(redacted_command)}): {detail}") from exc


def validate_candidate_tag(value: str) -> str:
    if "@" in value or not TAG_RE.fullmatch(value):
        raise VerificationError(
            f"candidate must be an explicit mutable tag without a digest: {value!r}"
        )
    return value


def resolve_remote_digest(tag: str) -> str:
    result = run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            "--format",
            "{{json .Manifest}}",
            tag,
        ]
    )
    try:
        manifest = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise VerificationError(f"registry returned an invalid manifest for {tag}") from exc
    digest = manifest.get("digest") if isinstance(manifest, dict) else None
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise VerificationError(f"registry returned no valid manifest digest for {tag}")
    return digest


def parse_probe(output: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    versions: dict[str, str] = {}
    packages: list[dict[str, str]] = []
    in_packages = False
    for line in output.splitlines():
        if line == "__PACKAGES_BEGIN__":
            in_packages = True
            continue
        if line == "__PACKAGES_END__":
            in_packages = False
            continue
        if in_packages:
            name, separator, version = line.partition("\t")
            base_name = name.split(":", 1)[0]
            if separator and base_name.startswith(PACKAGE_PREFIXES):
                packages.append({"name": name, "version": version})
            continue
        key, separator, value = line.partition("=")
        if separator:
            versions[key] = value
    required = {
        "os_id",
        "os_version",
        "node",
        "node_openssl",
        "bun",
        "bun_revision",
        "python",
        "python_openssl",
        "python_sqlite",
        "git",
        "java",
        "openssl_cli",
        "glibc",
    }
    missing = sorted(key for key in required if not versions.get(key, "").strip())
    if missing:
        raise VerificationError(f"runtime probe omitted required fields: {', '.join(missing)}")
    packages.sort(key=lambda item: (item["name"], item["version"]))
    return versions, packages


def read_scanner_report(path: Path) -> tuple[bytes, dict[str, Any]]:
    no_follow = getattr(os, "O_NOFOLLOW", None)
    if no_follow is None:
        raise VerificationError("this platform cannot safely open scanner output without symlinks")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | no_follow)
    except OSError as exc:
        raise VerificationError("scanner output is missing, inaccessible, or a symlink") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise VerificationError("scanner output is not a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            raw = handle.read(MAX_SCAN_REPORT_BYTES + 1)
        if len(raw) > MAX_SCAN_REPORT_BYTES:
            raise VerificationError("scanner output exceeds the 64 MiB evidence limit")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise VerificationError("scanner output root is not a JSON object")
        if parsed.get("SchemaVersion") != 2 or not isinstance(parsed.get("Results"), list):
            raise VerificationError("scanner output is not a Trivy schema-version 2 report")
        return raw, parsed
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerificationError("scanner did not produce valid Trivy JSON") from exc
    finally:
        os.close(descriptor)


def publish_evidence(path: Path, raw: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def inspect_candidate(
    role: str,
    tag: str,
    output_dir: Path,
    scanner_reference: str,
    scanner_cache: Path,
    scanner_output: Path,
) -> dict[str, Any]:
    # This pull is intentionally before remote resolution. It prevents a stale local tag from
    # being mistaken for current registry state while retaining a visible audit trail.
    run(["docker", "pull", tag])
    digest = resolve_remote_digest(tag)
    immutable_reference = f"{tag}@{digest}"
    run(["docker", "pull", immutable_reference])

    image = json.loads(
        run(["docker", "image", "inspect", "--format", "{{json .}}", immutable_reference]).stdout
    )
    if not isinstance(image, dict):
        raise VerificationError(f"docker returned invalid image metadata for {immutable_reference}")

    probe = run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/bin/sh",
            immutable_reference,
            "-c",
            PROBE_SCRIPT,
        ]
    )
    versions, packages = parse_probe(probe.stdout)

    report_name = f"{role}-high-critical.trivy.json"
    scan_path = scanner_output / report_name
    published_scan_path = output_dir / report_name
    output_mount = f"{scanner_output.resolve()}:/output"
    cache_mount = f"{scanner_cache.resolve()}:/cache"
    run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            cache_mount,
            "-v",
            output_mount,
            scanner_reference,
            "image",
            "--cache-dir",
            "/cache",
            "--skip-db-update",
            "--image-src",
            "remote",
            "--scanners",
            "vuln",
            "--severity",
            "HIGH,CRITICAL",
            "--format",
            "json",
            "--output",
            f"/output/{report_name}",
            immutable_reference,
        ]
    )
    try:
        raw_scan, scan = read_scanner_report(scan_path)
        findings = [
            finding
            for item in scan.get("Results", [])
            for finding in (item.get("Vulnerabilities") or [])
        ]
        severities = Counter(str(item.get("Severity", "unknown")).lower() for item in findings)
        sources = Counter(
            str((item.get("DataSource") or {}).get("Name", "unknown")) for item in findings
        )
    except (AttributeError, TypeError) as exc:
        raise VerificationError(f"scanner did not produce valid Trivy JSON for {role}") from exc
    publish_evidence(published_scan_path, raw_scan)

    return {
        "role": role,
        "candidate_tag": tag,
        "resolved_digest": digest,
        "immutable_reference": immutable_reference,
        "platform": {
            "os": image.get("Os"),
            "architecture": image.get("Architecture"),
            "variant": image.get("Variant"),
        },
        "runtime_versions": versions,
        "relevant_packages": packages,
        "scan": {
            "scanner": "Trivy",
            "severity": ["critical", "high"],
            "finding_count": len(findings),
            "unique_vulnerability_count": len(
                {str(item.get("VulnerabilityID")) for item in findings}
            ),
            "findings_by_severity": dict(sorted(severities.items())),
            "findings_by_advisory_source": dict(sorted(sources.items())),
            "report_file": report_name,
        },
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-candidate", default=os.environ.get("CONTAINER_BUILD_CANDIDATE"))
    parser.add_argument(
        "--runtime-candidate", default=os.environ.get("CONTAINER_RUNTIME_CANDIDATE")
    )
    parser.add_argument(
        "--scanner-candidate", default=os.environ.get("CONTAINER_SCANNER_CANDIDATE")
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(
            os.environ.get("CONTAINER_CANDIDATE_OUTPUT", "artifacts/container-candidates")
        ),
    )
    args = parser.parse_args()
    missing = [
        flag
        for flag, value in (
            ("--build-candidate", args.build_candidate),
            ("--runtime-candidate", args.runtime_candidate),
            ("--scanner-candidate", args.scanner_candidate),
        )
        if not value
    ]
    if missing:
        parser.error(f"missing required candidate setting(s): {', '.join(missing)}")
    return args


def main() -> int:
    args = parse_args()
    try:
        candidates = {
            "build": validate_candidate_tag(args.build_candidate),
            "runtime": validate_candidate_tag(args.runtime_candidate),
        }
        scanner_tag = validate_candidate_tag(args.scanner_candidate)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        run(["docker", "pull", scanner_tag])
        scanner_digest = resolve_remote_digest(scanner_tag)
        scanner_reference = f"{scanner_tag}@{scanner_digest}"
        run(["docker", "pull", scanner_reference])
        scanner_version = run(
            ["docker", "run", "--rm", scanner_reference, "version"]
        ).stdout.strip()
        with tempfile.TemporaryDirectory(prefix="gitferry-trivy-") as cache_name:
            private_root = Path(cache_name)
            scanner_cache = private_root / "cache"
            scanner_output = private_root / "output"
            scanner_cache.mkdir()
            scanner_output.mkdir()
            cache_mount = f"{scanner_cache.resolve()}:/cache"
            run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    cache_mount,
                    scanner_reference,
                    "image",
                    "--cache-dir",
                    "/cache",
                    "--download-db-only",
                    "--no-progress",
                ]
            )
            db_metadata_raw = run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    cache_mount,
                    "--entrypoint",
                    "/bin/cat",
                    scanner_reference,
                    "/cache/db/metadata.json",
                ]
            ).stdout
            try:
                db_metadata = json.loads(db_metadata_raw)
            except json.JSONDecodeError as exc:
                raise VerificationError("Trivy returned invalid vulnerability DB metadata") from exc
            records = [
                inspect_candidate(
                    role,
                    tag,
                    args.output_dir,
                    scanner_reference,
                    scanner_cache,
                    scanner_output,
                )
                for role, tag in candidates.items()
            ]
        report = {
            "schema_version": 1,
            "checked_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017 - Python 3.9 CLI
            "scanner_version": scanner_version,
            "scanner_candidate_tag": scanner_tag,
            "scanner_resolved_digest": scanner_digest,
            "scanner_database": db_metadata,
            "candidates": records,
        }
        report_path = args.output_dir / "report.json"
        report_path.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        if any(item["scan"]["finding_count"] for item in records):
            print(
                "container candidate verification found HIGH/CRITICAL vulnerabilities; "
                "official advisory triage is required",
                file=sys.stderr,
            )
            return 3
        return 0
    except VerificationError as exc:
        print(f"container candidate verification failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
