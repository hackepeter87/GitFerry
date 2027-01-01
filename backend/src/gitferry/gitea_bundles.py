"""Verified Git-bundle publication to a Gitea repository."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import ssl
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Final

from .connection_profiles import ProfileValidationError, normalize_url
from .git_bundle import (
    GitBundleError,
    GitBundleResult,
    GitImportResult,
    create_git_bundle,
    import_git_bundle,
)
from .git_refs import is_ref_map, ref_confirmation
from .operations import RemoteWriteConflict
from .provisioning import BundleIntent
from .source_snapshot import SourceSnapshotError, read_repository_identity
from .state_store import TargetConfirmation


class GiteaBundleError(RuntimeError):
    """Bundle validation or publication failed; a write outcome may be unknown."""


class GitStorageUnavailable(GiteaBundleError):
    """Git reported that its local or remote storage limit was reached."""


class GitReturnRefDrift(GiteaBundleError):
    """The selected ref was read successfully and differs from its fixed baseline."""

    def __init__(self, ref: str, expected: str | None, actual: str | None) -> None:
        super().__init__("target selected ref differs from the expected baseline")
        self.evidence = {
            "write_attempted": False,
            "ref": ref,
            "expected_oid": expected,
            "observed_state": {"ref": ref, "object_id": actual},
        }


_REPOSITORY: Final = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}/[A-Za-z0-9][A-Za-z0-9._-]{0,254}\Z"
)
_GIT_TIMEOUT: Final = 60


class GiteaBundlePusher(AbstractContextManager["GiteaBundlePusher"]):
    """Preflight and publish one verified bundle through authenticated Git HTTP."""

    def __init__(
        self,
        package_root: Path,
        work_root: Path,
        base_url: str,
        username: str,
        token: str,
        *,
        ca_file: Path | None = None,
    ) -> None:
        self.package_root = Path(package_root)
        self.work_root = Path(work_root)
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.token = token
        self.ca_file = Path(ca_file) if ca_file is not None else None
        self._prepared: dict[tuple[str, str, int], GitImportResult] = {}
        self._temporary: tempfile.TemporaryDirectory[str] | None = None
        self._validate_roots()

    def _validate_roots(self) -> None:
        if self.package_root.is_symlink() or not self.package_root.is_dir():
            raise GiteaBundleError("package root must be an owned directory")
        if self.work_root.exists() and (self.work_root.is_symlink() or not self.work_root.is_dir()):
            raise GiteaBundleError("work root must be an owned directory")
        self.work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.ca_file is not None and (self.ca_file.is_symlink() or not self.ca_file.is_file()):
            raise GiteaBundleError("CA file must be a regular file")
        try:
            self.base_url = normalize_url(self.base_url)
        except ProfileValidationError:
            raise GiteaBundleError("base URL must be HTTPS without credentials or query") from None
        if (
            not self.username
            or not self.token
            or any(
                character in value
                for character in "\r\n\0"
                for value in (self.username, self.token)
            )
        ):
            raise GiteaBundleError("valid local Git credentials are required")

    def _repository_url(self, repository: str) -> str:
        if not _REPOSITORY.fullmatch(repository):
            raise GiteaBundleError("invalid repository name")
        return f"{self.base_url}/{repository}.git"

    def _wiki_url(self, repository: str) -> str:
        if not _REPOSITORY.fullmatch(repository):
            raise GiteaBundleError("invalid repository name")
        return f"{self.base_url}/{repository}.wiki.git"

    def __enter__(self) -> GiteaBundlePusher:
        self._ensure_work_directory()
        return self

    def __exit__(self, *exc: object) -> None:
        self._prepared.clear()
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None

    def _ensure_work_directory(self) -> Path:
        if self._temporary is None:
            self._temporary = tempfile.TemporaryDirectory(
                prefix=f"gitferry-bundles-{os.getpid()}-", dir=self.work_root
            )
        return Path(self._temporary.name)

    def preflight(self, bundle: BundleIntent) -> GitImportResult:
        """Verify and import ``bundle`` once into an owned temporary bare repository."""

        key = (bundle.member, bundle.sha256, bundle.size)
        existing = self._prepared.get(key)
        if existing is not None:
            return existing
        work_directory = self._ensure_work_directory()
        destination_member = f"{hashlib.sha256(bundle.member.encode()).hexdigest()}.git"
        try:
            imported = import_git_bundle(
                self.package_root,
                bundle.member,
                bundle.sha256,
                bundle.size,
                work_directory,
                destination_member,
            )
        except (GitBundleError, OSError):
            raise GiteaBundleError("bundle preflight failed") from None
        self._prepared[key] = imported
        return imported

    def check_remote(
        self,
        repository: str,
        *,
        bundle: BundleIntent,
        expected_empty: bool,
        allowed_extra_refs: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Read the target's refs; never alters the remote repository."""

        expected = self._local_refs(self.preflight(bundle).destination)
        refs = self._git_remote("ls-remote", self._repository_url(repository), None)
        if expected_empty and refs:
            raise GiteaBundleError("target repository is not empty")
        if not expected_empty:
            allowed = allowed_extra_refs or {}
            if (
                any(refs.get(name) != sha for name, sha in expected.items())
                or (set(refs) - set(expected) - set(allowed))
                or any(refs.get(name) != sha for name, sha in allowed.items())
            ):
                raise GiteaBundleError("target repository has divergent refs")
        return refs

    def push(
        self,
        repository: str,
        *,
        bundle_member: str,
        bundle_sha256: str,
        bundle_size: int,
        expected_repository_id: str,
    ) -> TargetConfirmation:
        """Publish only to an empty target, or accept an exact previously completed replay."""

        bundle = BundleIntent(bundle_member, bundle_sha256, bundle_size)
        imported = self.preflight(bundle)
        expected = self._local_refs(imported.destination)
        self._verify_repository_id(repository, expected_repository_id)
        observed = self._git_remote("ls-remote", self._repository_url(repository), None)
        if observed:
            confirmed = self.check_remote(repository, bundle=bundle, expected_empty=False)
            return TargetConfirmation(
                expected_repository_id, None, observed_state=ref_confirmation(confirmed)
            )
        self._push_refs(self._repository_url(repository), expected, imported.destination)
        confirmed = self.check_remote(repository, bundle=bundle, expected_empty=False)
        return TargetConfirmation(
            expected_repository_id, None, observed_state=ref_confirmation(confirmed)
        )

    def export_bundle(
        self,
        repository: str,
        *,
        member: str,
        expected_repository_id: str,
        max_bytes: int | None = None,
        wiki: bool = False,
    ) -> GitBundleResult | None:
        """Capture a stable, bounded source mirror into the owned package root.

        Every remote read is authenticated through :meth:`_git_remote`, and
        identity/ref checks bracket the clone and bundle publication.  A
        source with no refs is a valid structure-only repository and therefore
        produces no synthetic bundle.
        """

        result: GitBundleResult | None = None
        try:
            with self.source_mirror(
                repository, expected_repository_id, max_bytes=max_bytes, wiki=wiki
            ) as clone_directory:
                if clone_directory is None:
                    return None
                result = create_git_bundle(
                    clone_directory, self.package_root, member, max_bytes=max_bytes
                )
                return result
        except GiteaBundleError:
            if result is not None and result.path.is_file() and not result.path.is_symlink():
                result.path.unlink(missing_ok=True)
            raise
        except (GitBundleError, OSError):
            if result is not None and result.path.is_file() and not result.path.is_symlink():
                result.path.unlink(missing_ok=True)
            raise GiteaBundleError("source bundle export failed") from None

    @contextmanager
    def source_mirror(
        self,
        repository: str,
        expected_repository_id: str,
        max_bytes: int | None = None,
        *,
        wiki: bool = False,
    ) -> Iterator[Path | None]:
        """Yield one stable authenticated source mirror, or ``None`` if empty."""

        if max_bytes is not None and max_bytes <= 0:
            raise GiteaBundleError("max_bytes must be positive")
        self._verify_repository_id(repository, expected_repository_id)
        url = self._wiki_url(repository) if wiki else self._repository_url(repository)
        before = self._git_remote("ls-remote", url, None)
        if not before:
            self._verify_repository_id(repository, expected_repository_id)
            if self._git_remote("ls-remote", url, None):
                raise GiteaBundleError("source refs changed during export")
            yield None
            self._verify_repository_id(repository, expected_repository_id)
            if self._git_remote("ls-remote", url, None):
                raise GiteaBundleError("source refs changed during export")
            return

        work_directory = self._ensure_work_directory()
        clone_directory = Path(tempfile.mkdtemp(prefix="gitferry-source-", dir=work_directory))
        try:
            self._run_git(["clone", "--mirror", url, os.fspath(clone_directory)], cwd=None)
            if max_bytes is not None:
                used = 0
                for path in clone_directory.rglob("*"):
                    if path.is_file() and not path.is_symlink():
                        used += path.stat().st_size
                        if used > max_bytes:
                            raise GiteaBundleError(
                                "source clone exceeds the configured capture limit"
                            )
            if self._local_refs(clone_directory) != before:
                raise GiteaBundleError("source refs changed during export")
            if self._git_remote("ls-remote", url, None) != before:
                raise GiteaBundleError("source refs changed during export")
            self._verify_repository_id(repository, expected_repository_id)
            yield clone_directory
            if self._git_remote("ls-remote", url, None) != before:
                raise GiteaBundleError("source refs changed during export")
            self._verify_repository_id(repository, expected_repository_id)
        except GiteaBundleError:
            raise
        except OSError:
            raise GiteaBundleError("source mirror failed") from None
        finally:
            shutil.rmtree(clone_directory, ignore_errors=True)

    def push_wiki_bundle(
        self,
        repository: str,
        bundle_member: str,
        bundle_sha256: str,
        bundle_size: int,
        expected_repository_id: str,
        expected_refs: Mapping[str, str],
    ) -> TargetConfirmation:
        """Publish wiki refs without adopting or deleting an existing ref."""

        imported = self.preflight(BundleIntent(bundle_member, bundle_sha256, bundle_size))
        self._verify_repository_id(repository, expected_repository_id)
        url = self._wiki_url(repository)
        current = self._git_remote("ls-remote", url, None)
        if current != dict(expected_refs):
            raise GiteaBundleError("target wiki refs differ from the expected state")
        desired = self._local_refs(imported.destination)
        if not set(current).issubset(desired):
            raise GiteaBundleError("wiki push would delete an existing ref")
        args = ["push", "--atomic"]
        for ref in sorted(desired):
            args.append(f"--force-with-lease={ref}:{current.get(ref, '')}")
        args.append(url)
        args.extend(f"{desired[ref]}:{ref}" for ref in sorted(desired))
        self._run_git(args, cwd=imported.destination)
        observed = self._git_remote("ls-remote", url, None)
        if observed != desired:
            raise GiteaBundleError("target wiki refs differ after push")
        self._verify_repository_id(repository, expected_repository_id)
        return TargetConfirmation(
            expected_repository_id, None, observed_state=ref_confirmation(observed)
        )

    def push_return_ref(
        self,
        repository: str,
        *,
        bundle_member: str,
        bundle_sha256: str,
        bundle_size: int,
        expected_repository_id: str,
        ref: str,
        expected_old_oid: str | None,
        desired_oid: str,
        protected_refs: set[str] | frozenset[str] = frozenset(),
    ) -> TargetConfirmation:
        """Publish one selected branch/tag ref from a verified return bundle.

        The remote is read before and after a normal (non-force) push.  Only the
        selected ref may change; all other refs must remain byte-for-byte equal.
        """

        bundle = BundleIntent(bundle_member, bundle_sha256, bundle_size)
        try:
            imported = self.preflight(bundle)
            current = self._check_return_ref(
                repository,
                imported.destination,
                expected_repository_id=expected_repository_id,
                ref=ref,
                expected_old_oid=expected_old_oid,
                desired_oid=desired_oid,
                protected_refs=protected_refs,
            )
        except GitReturnRefDrift as exc:
            raise RemoteWriteConflict(
                str(exc), conflict_type="git_target_drift", evidence=exc.evidence
            ) from None
        except GiteaBundleError as exc:
            raise RemoteWriteConflict(
                str(exc),
                conflict_type="git-ref-precondition",
                evidence={"write_attempted": False, "repository": repository, "ref": ref},
            ) from None
        if current.get(ref) == desired_oid:
            return TargetConfirmation(
                expected_repository_id,
                None,
                observed_state=ref_confirmation(current),
            )

        url = self._repository_url(repository)
        # Bind the write to the exact object observed during preflight.  An
        # empty expected value intentionally means that the ref must still be
        # absent (new-ref semantics).  The lease closes the read-before-write
        # window: a concurrent target update is rejected by Git itself.
        expected = expected_old_oid or ""
        self._run_git(
            [
                "push",
                "--atomic",
                f"--force-with-lease={ref}:{expected}",
                url,
                f"{desired_oid}:{ref}",
            ],
            cwd=imported.destination,
        )
        observed = self._git_remote("ls-remote", url, None)
        if observed.get(ref) != desired_oid:
            raise GiteaBundleError("target selected ref differs after push")
        for name, oid in current.items():
            if name != ref and observed.get(name) != oid:
                raise GiteaBundleError("unselected target ref changed during return")
        self._verify_repository_id(repository, expected_repository_id)
        return TargetConfirmation(
            expected_repository_id,
            None,
            observed_state=ref_confirmation(observed),
        )

    def preflight_return_ref(
        self,
        repository: str,
        *,
        bundle_member: str,
        bundle_sha256: str,
        bundle_size: int,
        expected_repository_id: str,
        ref: str,
        expected_old_oid: str | None,
        desired_oid: str,
        protected_refs: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, str]:
        """Prove every deterministic return precondition without a remote write."""

        imported = self.preflight(BundleIntent(bundle_member, bundle_sha256, bundle_size))
        return self._check_return_ref(
            repository,
            imported.destination,
            expected_repository_id=expected_repository_id,
            ref=ref,
            expected_old_oid=expected_old_oid,
            desired_oid=desired_oid,
            protected_refs=protected_refs,
        )

    def read_repository_refs(
        self, repository: str, *, expected_repository_id: str
    ) -> dict[str, str]:
        """Read refs only after proving the locally mapped repository identity."""

        self._verify_repository_id(repository, expected_repository_id)
        observed = self._git_remote("ls-remote", self._repository_url(repository), None)
        self._verify_repository_id(repository, expected_repository_id)
        return observed

    def _check_return_ref(
        self,
        repository: str,
        imported_repository: Path,
        *,
        expected_repository_id: str,
        ref: str,
        expected_old_oid: str | None,
        desired_oid: str,
        protected_refs: set[str] | frozenset[str],
    ) -> dict[str, str]:
        if not is_ref_map({ref: desired_oid}):
            raise GiteaBundleError("invalid return ref or object id")
        if expected_old_oid is not None and not is_ref_map({ref: expected_old_oid}):
            raise GiteaBundleError("invalid expected return ref object id")
        if ref not in protected_refs and not (
            ref.startswith("refs/heads/") or ref.startswith("refs/tags/")
        ):
            raise GiteaBundleError("only branch and tag refs can be returned")
        if ref in protected_refs:
            raise GiteaBundleError("selected ref is protected")
        if ref.startswith("refs/tags/") and expected_old_oid is not None:
            raise GiteaBundleError("existing tag changes are not supported")
        try:
            self._run_git(["cat-file", "-e", desired_oid], cwd=imported_repository)
        except GiteaBundleError:
            raise GiteaBundleError(
                "desired Git object is not present in the return bundle"
            ) from None
        current = self.read_repository_refs(
            repository, expected_repository_id=expected_repository_id
        )
        if current.get(ref) != expected_old_oid:
            raise GitReturnRefDrift(ref, expected_old_oid, current.get(ref))
        if ref.startswith("refs/heads/") and expected_old_oid is not None:
            try:
                self._run_git(
                    ["merge-base", "--is-ancestor", expected_old_oid, desired_oid],
                    cwd=imported_repository,
                )
            except GiteaBundleError:
                raise GiteaBundleError("return branch update is not a fast-forward") from None
        return current

    def _verify_repository_id(self, repository: str, expected: str) -> None:
        if not _REPOSITORY.fullmatch(repository):
            raise GiteaBundleError("invalid repository name")
        try:
            verify = ssl.create_default_context(
                cafile=str(self.ca_file) if self.ca_file else os.environ.get("SSL_CERT_FILE")
            )
            actual = read_repository_identity(self.base_url, self.token, verify, repository)
        except (SourceSnapshotError, ValueError, OSError):
            raise GiteaBundleError("repository identity check failed") from None
        if actual != expected:
            raise GiteaBundleError("repository id does not match the expected mapping")

    def _push_refs(self, url: str, refs: Mapping[str, str], repository: Path) -> None:
        if not refs:
            raise GiteaBundleError("bundle contains no refs")
        args = ["push", "--atomic"]
        for ref in refs:
            args.append(f"--force-with-lease={ref}:")
        args.append(url)
        args.extend(f"{sha}:{ref}" for ref, sha in refs.items())
        self._run_git(args, cwd=repository)

    def _local_refs(self, repository: Path) -> dict[str, str]:
        try:
            result = self._run_git(["show-ref"], cwd=repository)
        except GiteaBundleError as exc:
            if "exit status 1" in str(exc):
                return {}
            raise
        return {
            ref: sha
            for sha, ref in (line.split(" ", 1) for line in result.stdout.splitlines())
            if ref != "HEAD"
        }

    def _git_remote(self, command: str, url: str, cwd: Path | None) -> dict[str, str]:
        if command != "ls-remote":
            raise GiteaBundleError("only remote ref reads are allowed here")
        args = [command, "--refs", url]
        result = self._run_git(args, cwd=cwd)
        return {
            ref: sha
            for sha, ref in (line.split("\t", 1) for line in result.stdout.splitlines())
            if ref != "HEAD"
        }

    def _run_git(self, args: list[str], *, cwd: Path | None) -> subprocess.CompletedProcess[str]:
        # Pass the token only in the child environment. Git executes the static
        # credential helper without creating an executable on the work mount.
        helper = (
            'credential.helper=!f() { if test "$1" = get; then '
            """printf 'password=%s\\n\\n' "$GITFERRY_GIT_TOKEN"; fi; }; f"""
        )
        env = {
            "PATH": os.environ.get("PATH", ""),
            "TMPDIR": os.fspath(self.work_root),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GITFERRY_GIT_TOKEN": self.token,
        }
        if self.ca_file is not None:
            env["GIT_SSL_CAINFO"] = str(self.ca_file)
        elif os.environ.get("SSL_CERT_FILE"):
            env["GIT_SSL_CAINFO"] = os.environ["SSL_CERT_FILE"]
        command = [
            "git",
            "-c",
            f"credential.username={self.username}",
            "-c",
            "credential.helper=",
            "-c",
            helper,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "http.followRedirects=false",
            "-c",
            "http.sslVerify=true",
            "--no-optional-locks",
            *args,
        ]
        try:
            return subprocess.run(  # noqa: S603
                command,
                cwd=cwd,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT,
            )
        except subprocess.CalledProcessError as exc:
            reason = "command failure"
            diagnostic = (exc.stderr or "").lower()
            if "no space left on device" in diagnostic or "disk quota exceeded" in diagnostic:
                raise GitStorageUnavailable("Git reported a storage capacity failure") from None
            for marker, category in (
                ("certificate", "TLS verification failed"),
                ("authentication", "authentication rejected"),
                ("could not read", "credentials unavailable"),
                ("not found", "repository unavailable"),
                ("unable to access", "remote unavailable"),
            ):
                if marker in diagnostic:
                    reason = category
                    break
            raise GiteaBundleError(
                f"git {args[0]} failed (exit status {exc.returncode}; {reason})"
            ) from None
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise GitStorageUnavailable("Git reported a storage capacity failure") from None
            raise GiteaBundleError(f"git {args[0]} failed") from None
        except subprocess.TimeoutExpired:
            raise GiteaBundleError(f"git {args[0]} failed") from None


__all__ = ["GiteaBundleError", "GiteaBundlePusher"]
