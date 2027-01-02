"""Launch the installed OCI application with its production cookie policy and UID."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import gitferry
from gitferry.server import main


def wait_for_cancellation(
    root: Path, phase: str, facts: dict[str, object], requested: Callable[[], bool]
) -> None:
    """Keep the real worker at a known boundary until SQLite records the operator's stop."""
    (root / f"{phase}-boundary.json").write_text(json.dumps(facts))
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        if requested():
            return
        time.sleep(0.1)
    raise RuntimeError(f"cancellation was never recorded at the {phase} boundary")


def read_cancellation_boundary(root: Path, phase: str) -> dict[str, object]:
    path = root / f"{phase}-boundary.json"
    deadline = time.monotonic() + 85
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.1)
    raise RuntimeError(f"worker did not reach the {phase} boundary")


def hold_at_interruption_boundary(root: Path, phase: str, facts: dict[str, object]) -> None:
    """Expose a deterministic post-read boundary while the parent kills this process."""
    (root / f"{phase}-boundary.json").write_text(json.dumps(facts))
    time.sleep(45)
    raise RuntimeError(f"process interruption was not delivered at the {phase} boundary")


def serve(root: Path) -> None:
    # Fixture setup needs local container administration; the application does not.
    # Only this fixed, run-owned context is handed to the image's normal runtime UID.
    if root.parent != Path("/state") or root.name not in {
        "source-export",
        "package-admission",
        "package-collision",
    }:
        raise RuntimeError("unexpected browser runtime context")
    for path in [root, *root.rglob("*")]:
        if path.is_symlink():
            raise RuntimeError("fixture runtime contains a symbolic link")
        os.chown(path, 10001, 10001)
    os.setgroups([])
    os.setgid(10001)
    os.setuid(10001)
    module = Path(gitferry.__file__).resolve()
    if not str(module).startswith("/usr/local/lib/"):
        raise RuntimeError("application was not imported from the installed image")
    (root / "browser-runtime.json").write_text(
        json.dumps(
            {
                "uid": os.getuid(),
                "gid": os.getgid(),
                "installed_application": True,
                "production_entrypoint": "gitferry.server",
                "secure_cookie_policy": True,
            }
        )
    )
    os.environ["GITFERRY_HOST"] = "127.0.0.1"
    main()


def process_exited(status_path: Path) -> bool:
    """Read proc state once; termination may remove it between any two syscalls."""
    try:
        status = status_path.read_text()
    except FileNotFoundError:
        return True
    return status.split(") ", 1)[1].startswith("Z")
