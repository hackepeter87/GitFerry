"""Verify the OS capacity boundary with real Git on isolated Linux mounts."""

from __future__ import annotations

import errno
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

from gitferry.gitea_bundles import GiteaBundlePusher, GitStorageUnavailable
from gitferry.runtime import RuntimePaths, RuntimeStorageError, initialize_runtime

MIB = 1024**2
DATA = Path("/probe-data")
STATE = Path("/probe-state")
SEED = Path("/probe-seed")


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ("git", *args),  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(SEED),
            "TMPDIR": str(DATA / "work"),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
    )


def main() -> None:
    if os.geteuid() == 0 or not all(path.is_mount() for path in (DATA, STATE, SEED)):
        raise RuntimeError("run as non-root with all three dedicated fixture mounts")
    paths = RuntimePaths(STATE / "fixture.sqlite3", DATA / "packages", DATA / "work", DATA)
    for path in (paths.package_directory, paths.work_directory):
        path.mkdir(mode=0o700)
    context = initialize_runtime(paths)
    context.store.register_instance("before", "Before failure", "https://before.invalid", "before")

    repository = SEED / "synthetic"
    git("init", "--initial-branch=main", str(repository))
    with (repository / "payload").open("xb") as file:
        for _ in range(10):
            file.write(os.urandom(MIB))
    git("-C", str(repository), "add", "payload")
    git(
        "-C",
        str(repository),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Synthetic payload",
    )

    pressure = DATA / "pressure"
    with pressure.open("xb") as file:
        chunk = b"\0" * MIB
        for _ in range(8):
            file.write(chunk)
    destination = paths.work_directory / "mirror.git"
    clone = ["clone", "--mirror", "--no-local", str(repository), str(destination)]
    adapter = GiteaBundlePusher(
        paths.package_directory, paths.work_directory, "https://git.invalid", "synthetic", "fixture"
    )
    try:
        adapter._run_git(clone, cwd=None)
    except GitStorageUnavailable:
        pass
    else:
        raise RuntimeError("Git clone did not hit the isolated filesystem capacity")
    if destination.exists() or any(paths.package_directory.iterdir()):
        raise RuntimeError("failed clone left a package or a published mirror")

    with pressure.open("ab", buffering=0) as file:
        page_size = os.statvfs(DATA).f_frsize
        available = os.statvfs(DATA).f_bavail
        for _ in range(available + 1):
            try:
                file.write(b"\0" * page_size)
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise
                break
        else:
            raise RuntimeError("could not completely fill the transfer mount")
    if os.statvfs(DATA).f_bavail:
        raise RuntimeError("transfer mount still has free blocks")
    context.store.register_instance("after", "During ENOSPC", "https://after.invalid", "after")
    context.store.validate_integrity()

    pressure.unlink()
    adapter._run_git(clone, cwd=None)
    expected = git("-C", str(repository), "rev-parse", "refs/heads/main").stdout
    actual = git("-C", str(destination), "rev-parse", "refs/heads/main").stdout
    if actual != expected:
        raise RuntimeError("retried mirror has different Git refs")

    absent = DATA / "unmounted"
    try:
        initialize_runtime(replace(paths, data_mount=absent))
    except RuntimeStorageError:
        if absent.exists():
            raise RuntimeError("missing mount was silently recreated") from None
    else:
        raise RuntimeError("missing data mount was accepted")

    print(
        json.dumps(
            {
                "state_and_data_devices_distinct": STATE.stat().st_dev != DATA.stat().st_dev,
                "data_capacity_bytes": os.statvfs(DATA).f_blocks * os.statvfs(DATA).f_frsize,
                "git_clone_enospc": True,
                "state_write_during_data_enospc": True,
                "replay_refs_match": True,
                "missing_mount_refused": True,
                "uid": os.geteuid(),
                "kernel": os.uname().release,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
