#!/usr/bin/env python3
"""Resolve mutable container candidates and inspect only immutable references."""

from __future__ import annotations

import argparse
import json
import re
import shutil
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
    "ca-certificates",
    "libc6",
    "libssl",
    "nodejs",
    "openjdk",
    "openssl",
    "python3",
)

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
if command -v node >/dev/null 2>&1; then
  printf 'node=%s\n' "$(node --version)"
  printf 'node_openssl=%s\n' "$(node -p 'process.versions.openssl')"
else
  printf 'node=not-installed\n'
  printf 'node_openssl=not-installed\n'
fi
if command -v python >/dev/null 2>&1; then
  printf 'python=%s\n' "$(python --version 2>&1)"
  printf 'python_openssl=%s\n' "$(python -c 'import ssl; print(ssl.OPENSSL_VERSION)')"
else
  printf 'python=not-installed\n'
  printf 'python_openssl=not-installed\n'
fi
if command -v java >/dev/null 2>&1; then
  printf 'java=%s\n' "$(java -version 2>&1 | sed -n '1p')"
else
  printf 'java=not-installed\n'
fi
if command -v openssl >/dev/null 2>&1; then
  printf 'openssl_cli=%s\n' "$(openssl version)"
else
  printf 'openssl_cli=not-installed\n'
fi
if command -v getconf >/dev/null 2>&1; then
  printf 'glibc=%s\n' "$(getconf GNU_LIBC_VERSION 2>/dev/null || printf unknown)"
else
  printf 'glibc=unknown\n'
fi
printf '%s\n' '__PACKAGES_BEGIN__'
if command -v dpkg-query >/dev/null 2>&1; then
  dpkg-query -W -f='${binary:Package}\t${Version}\n'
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
    required = {"os_id", "os_version", "node", "python", "java", "glibc"}
    missing = sorted(required - versions.keys())
    if missing:
        raise VerificationError(f"runtime probe omitted required fields: {', '.join(missing)}")
    packages.sort(key=lambda item: (item["name"], item["version"]))
    return versions, packages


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
        scan = json.loads(scan_path.read_text(encoding="utf-8"))
        findings = [
            finding
            for item in scan.get("Results", [])
            for finding in (item.get("Vulnerabilities") or [])
        ]
        severities = Counter(str(item.get("Severity", "unknown")).lower() for item in findings)
        sources = Counter(
            str((item.get("DataSource") or {}).get("Name", "unknown")) for item in findings
        )
    except (OSError, json.JSONDecodeError, AttributeError, TypeError) as exc:
        raise VerificationError(f"scanner did not produce valid Trivy JSON for {role}") from exc
    shutil.copyfile(scan_path, published_scan_path)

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
    parser.add_argument("--build-candidate", required=True)
    parser.add_argument("--runtime-candidate", required=True)
    parser.add_argument("--scanner-candidate", required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/container-candidates"))
    return parser.parse_args()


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
