from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts" / "check_container_candidates.py"
DOCKERFILE = ROOT / "containers" / "gitferry.Dockerfile"
DIGEST = "sha256:" + "a" * 64


def test_runtime_probe_fails_when_installed_python_cannot_load_sqlite(tmp_path: Path) -> None:
    python = tmp_path / "python"
    python.write_text(
        "#!/bin/sh\ncase \"$*\" in *sqlite3*) exit 42 ;; *) printf 'synthetic version\\n' ;; esac\n"
    )
    python.chmod(stat.S_IRUSR | stat.S_IXUSR)
    probe = runpy.run_path(str(SCRIPT))["PROBE_SCRIPT"]
    result = subprocess.run(  # noqa: S603 - runs the checked-in probe with a synthetic command
        ["/bin/sh", "-c", probe], env={"PATH": str(tmp_path)}, check=False, capture_output=True
    )
    assert result.returncode == 42


def test_runtime_probe_distinguishes_bun_from_its_node_compatibility_alias(
    tmp_path: Path,
) -> None:
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\ncase \"$1\" in -p) printf '1.5.0\\n';; *) exit 42;; esac\n")
    node.chmod(stat.S_IRUSR | stat.S_IXUSR)
    bun = tmp_path / "bun"
    bun.write_text(
        "#!/bin/sh\ncase \"$1\" in --version) printf '1.5.0\\n';; "
        "--revision) printf '1.5.0+synthetic\\n';; *) exit 43;; esac\n"
    )
    bun.chmod(stat.S_IRUSR | stat.S_IXUSR)
    module = runpy.run_path(str(SCRIPT))
    result = subprocess.run(  # noqa: S603 - runs the checked-in probe with synthetic commands
        ["/bin/sh", "-c", module["PROBE_SCRIPT"]],
        env={"PATH": str(tmp_path)},
        check=True,
        capture_output=True,
        text=True,
    )
    versions, _ = module["parse_probe"](result.stdout)
    assert versions["bun"] == "1.5.0"
    assert versions["bun_revision"] == "1.5.0+synthetic"
    assert versions["node"] == "not-installed"
    assert versions["node_openssl"] == "not-installed"


def test_runtime_probe_fails_when_node_alias_cannot_be_identified(tmp_path: Path) -> None:
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\nprintf 'partial response\\n'; exit 41\n")
    node.chmod(stat.S_IRUSR | stat.S_IXUSR)
    probe = runpy.run_path(str(SCRIPT))["PROBE_SCRIPT"]
    result = subprocess.run(  # noqa: S603 - runs the checked-in probe with a synthetic command
        ["/bin/sh", "-c", probe], env={"PATH": str(tmp_path)}, check=False, capture_output=True
    )
    assert result.returncode == 41


def test_default_candidates_match_the_dockerfile_base_tags() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    build = re.search(r"^FROM ([^@ ]+)@sha256:[0-9a-f]{64} AS frontend-build$", dockerfile, re.M)
    runtime = re.search(r"^FROM ([^@ ]+)@sha256:[0-9a-f]{64}$", dockerfile, re.M)
    assert build is not None
    assert runtime is not None
    assert f"CONTAINER_BUILD_CANDIDATE ?= {build.group(1)}" in makefile
    assert f"CONTAINER_RUNTIME_CANDIDATE ?= {runtime.group(1)}" in makefile
    assert "export CONTAINER_BUILD_CANDIDATE CONTAINER_RUNTIME_CANDIDATE" in makefile
    make = shutil.which("make")
    assert make is not None
    dry_run = subprocess.run(  # noqa: S603
        [
            make,
            "-n",
            "container-candidate-audit",
            "CONTAINER_BUILD_CANDIDATE=registry.example/build:tag; printf INJECTED",
            "CONTAINER_CANDIDATE_OUTPUT=/tmp/evidence with spaces",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "printf INJECTED" not in dry_run.stdout
    assert any(
        line.endswith("scripts/check_container_candidates.py")
        for line in dry_run.stdout.splitlines()
    )


def test_candidate_audit_fresh_pulls_and_uses_only_immutable_runtime_refs(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "docker.log"
    state = tmp_path / "state.json"
    docker = fake_bin / "docker"
    docker.write_text(
        f'''#!/usr/bin/env python3
import json
import os
import pathlib
import sys

DIGEST = {DIGEST!r}
args = sys.argv[1:]
log = pathlib.Path(os.environ["FAKE_DOCKER_LOG"])
state_path = pathlib.Path(os.environ["FAKE_DOCKER_STATE"])
state = (
    json.loads(state_path.read_text())
    if state_path.exists()
    else {{"fresh": [], "immutable": []}}
)
with log.open("a") as handle:
    handle.write(json.dumps(args) + "\\n")

def save():
    state_path.write_text(json.dumps(state))

if args[:1] == ["pull"]:
    ref = args[1]
    if os.environ.get("FAKE_DOCKER_FAIL_PULL") == ref:
        sys.exit("synthetic pull failure")
    if "@" in ref:
        tag, digest = ref.rsplit("@", 1)
        if tag not in state["fresh"] or digest != DIGEST:
            sys.exit("immutable pull preceded fresh tag pull or used wrong digest")
        state["immutable"].append(ref)
    else:
        state["fresh"].append(ref)
    save()
elif args[:3] == ["buildx", "imagetools", "inspect"]:
    tag = args[-1]
    if tag not in state["fresh"]:
        sys.exit("remote resolution preceded fresh pull")
    digest = "sha512:not-valid" if os.environ.get("FAKE_DOCKER_BAD_DIGEST") else DIGEST
    print(json.dumps({{"digest": digest, "mediaType": "application/vnd.oci.image.index.v1+json"}}))
elif args[:2] == ["image", "inspect"]:
    ref = args[-1]
    if "@" not in ref or ref not in state["immutable"]:
        sys.exit("image inspection did not use a pulled immutable reference")
    print(json.dumps({{"Os": "linux", "Architecture": "amd64", "Variant": None}}))
elif args[:1] == ["run"]:
    immutable_refs = [value for value in args if "@sha256:" in value]
    if not immutable_refs or any(ref not in state["immutable"] for ref in immutable_refs):
        sys.exit("docker run did not use a pulled immutable reference")
    if "/bin/sh" in args:
        ref = args[args.index("/bin/sh") + 1]
        if "@" not in ref:
            sys.exit("runtime probe used a mutable tag")
        if "/runtime:" in ref:
            if "apk list --installed --manifest" not in args[-1]:
                sys.exit("Alpine candidate did not query its package database")
            print("""os_id=alpine
os_version=3.25.1
node=not-installed
node_openssl=not-installed
bun=not-installed
bun_revision=not-installed
python=Python 3.13.18
python_openssl=OpenSSL 3.5.10
python_sqlite=3.54.1
git=git version 2.56.1
java=not-installed
openssl_cli=not-installed
glibc=not-installed
__PACKAGES_BEGIN__
git\\t2.56.1-r0
musl\\t1.2.6-r9
sqlite-libs\\t3.54.1-r2
__PACKAGES_END__""")
        else:
            print("""os_id=debian
os_version=12
node=v24.14.0
node_openssl=3.5.2
bun=not-installed
bun_revision=not-installed
python=Python 3.13.9
python_openssl=OpenSSL 3.5.2
python_sqlite=3.46.1
git=not-installed
java=not-installed
openssl_cli=OpenSSL 3.5.2
glibc=glibc 2.36
__PACKAGES_BEGIN__
libc6:amd64\\t2.36-9
libssl3:amd64\\t3.0.17
unrelated\\t1.0
__PACKAGES_END__""")
    elif args[-1] == "version":
        print("Version: 0.77.0")
    elif "--download-db-only" in args:
        cache_mount = args[args.index("-v") + 1]
        cache = pathlib.Path(cache_mount.split(":", 1)[0])
        (cache / "db").mkdir(parents=True, exist_ok=True)
        (cache / "db" / "metadata.json").write_text(
            json.dumps({{"Version": 2, "UpdatedAt": "2026-12-12T00:00:00Z"}})
        )
    elif "/bin/cat" in args:
        cache_mount = args[args.index("-v") + 1]
        cache = pathlib.Path(cache_mount.split(":", 1)[0])
        print((cache / "db" / "metadata.json").read_text())
    elif "--format" in args and "json" in args:
        candidate = args[-1]
        if "@" not in candidate or candidate not in state["immutable"]:
            sys.exit("scanner did not use the pulled immutable candidate")
        mounts = [args[index + 1] for index, value in enumerate(args) if value == "-v"]
        output_mount = next(item for item in mounts if item.endswith(":/output"))
        if os.environ.get("FAKE_DOCKER_FAIL_SCAN"):
            sys.exit("synthetic failure exposed " + output_mount)
        output_root = pathlib.Path(output_mount.split(":", 1)[0])
        output = output_root / pathlib.Path(args[args.index("--output") + 1]).name
        if os.environ.get("FAKE_DOCKER_SYMLINK_SCAN"):
            output.symlink_to(os.environ["FAKE_DOCKER_SYMLINK_TARGET"])
        elif os.environ.get("FAKE_DOCKER_FIFO_SCAN"):
            os.mkfifo(output)
        elif os.environ.get("FAKE_DOCKER_MALFORMED_SCAN"):
            output.write_text("{{}}")
        else:
            output.write_text(json.dumps({{"SchemaVersion": 2, "Results": []}}))
    else:
        sys.exit("unexpected docker run invocation: " + repr(args))
else:
    sys.exit("unexpected docker invocation: " + repr(args))
''',
        encoding="utf-8",
    )
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)

    output_dir = tmp_path / "evidence with spaces"
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    env["FAKE_DOCKER_LOG"] = str(log)
    env["FAKE_DOCKER_STATE"] = str(state)
    env["CONTAINER_BUILD_CANDIDATE"] = "registry.example/build:current"
    env["CONTAINER_RUNTIME_CANDIDATE"] = "registry.example/runtime:current"
    env["CONTAINER_SCANNER_CANDIDATE"] = "registry.example/scanner:current"
    env["CONTAINER_CANDIDATE_OUTPUT"] = str(output_dir)
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads((output_dir / "report.json").read_text())
    assert [item["role"] for item in report["candidates"]] == ["build", "runtime"]
    assert all(item["resolved_digest"] == DIGEST for item in report["candidates"])
    assert report["scanner_resolved_digest"] == DIGEST
    assert report["candidates"][0]["relevant_packages"] == [
        {"name": "libc6:amd64", "version": "2.36-9"},
        {"name": "libssl3:amd64", "version": "3.0.17"},
    ]
    runtime = report["candidates"][1]
    assert runtime["runtime_versions"]["python_sqlite"] == "3.54.1"
    assert runtime["runtime_versions"]["git"] == "git version 2.56.1"
    assert runtime["relevant_packages"] == [
        {"name": "git", "version": "2.56.1-r0"},
        {"name": "musl", "version": "1.2.6-r9"},
        {"name": "sqlite-libs", "version": "3.54.1-r2"},
    ]

    commands = [json.loads(line) for line in log.read_text().splitlines()]
    for tag in ("registry.example/build:current", "registry.example/runtime:current"):
        immutable = f"{tag}@{DIGEST}"
        mutable_pull = commands.index(["pull", tag])
        resolve = next(
            index
            for index, command in enumerate(commands)
            if command[:3] == ["buildx", "imagetools", "inspect"] and command[-1] == tag
        )
        immutable_pull = commands.index(["pull", immutable])
        runtime = next(
            index
            for index, command in enumerate(commands)
            if command[:1] == ["run"] and immutable in command
        )
        assert mutable_pull < resolve < immutable_pull < runtime
        assert not any(command[:1] == ["run"] and tag in command for command in commands)

    state.unlink()
    env["FAKE_DOCKER_FAIL_SCAN"] = "1"
    failed = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert failed.returncode == 2
    assert "gitferry-trivy-" not in failed.stderr
    assert "<host-path>:/output" in failed.stderr

    state.unlink()
    env.pop("FAKE_DOCKER_FAIL_SCAN")
    env["FAKE_DOCKER_BAD_DIGEST"] = "1"
    bad_digest = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert bad_digest.returncode == 2
    assert "no valid manifest digest" in bad_digest.stderr

    state.unlink()
    env.pop("FAKE_DOCKER_BAD_DIGEST")
    env["FAKE_DOCKER_FAIL_PULL"] = "registry.example/build:current"
    failed_pull = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert failed_pull.returncode == 2
    assert "synthetic pull failure" in failed_pull.stderr

    state.unlink()
    env.pop("FAKE_DOCKER_FAIL_PULL")
    secret = tmp_path / "private.json"
    secret.write_text('{"private": "must-not-be-published"}')
    env["FAKE_DOCKER_SYMLINK_SCAN"] = "1"
    env["FAKE_DOCKER_SYMLINK_TARGET"] = str(secret)
    symlink_scan = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert symlink_scan.returncode == 2
    assert "symlink" in symlink_scan.stderr
    published = (output_dir / "build-high-critical.trivy.json").read_text()
    assert "must-not-be-published" not in published

    state.unlink()
    env.pop("FAKE_DOCKER_SYMLINK_SCAN")
    env.pop("FAKE_DOCKER_SYMLINK_TARGET")
    env["FAKE_DOCKER_FIFO_SCAN"] = "1"
    fifo_scan = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
        env=env,
    )
    assert fifo_scan.returncode == 2
    assert "regular file" in fifo_scan.stderr

    state.unlink()
    env.pop("FAKE_DOCKER_FIFO_SCAN")
    env["FAKE_DOCKER_MALFORMED_SCAN"] = "1"
    malformed_scan = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert malformed_scan.returncode == 2
    assert "schema-version 2" in malformed_scan.stderr
