# Delivery and release evidence

## Planning and execution

GitFerry work is tracked in public issues and one concrete SemVer milestone per delivery. Each
issue owns a coherent capability or user flow. The private **GitFerry Roadmap** Project supplies
Backlog → Ready → In Progress → In Review → Done status and operational metadata; it must not
contradict the issue or milestone.

For every change:

1. define the issue and dependencies;
2. branch from current `main`;
3. implement and run the issue-specific local gates;
4. open or update the linked pull request;
5. run hosted checks for the current commit;
6. obtain a separate AI review of the actual diff and evidence;
7. resolve findings and rerun invalidated checks/review;
8. squash merge and verify the integrated `main` result;
9. close the issue only after its acceptance criteria and documentation are complete.

Repository rules, not prose alone, enforce stable required checks after the initial hosted runs
establish their names. An implementation may not weaken its own gate. Control changes receive a
separate risk review.

## Recovery and continuation

On every start or resume, inspect the working tree and branch, open pull requests, active Project
items, issue dependencies, current check conclusions, and unresolved review findings. Continue an
existing branch/PR before selecting the highest-priority Ready issue. Durable GitHub state prevents
duplicate work; a label or milestone by itself is not an executing agent.

The repository configuration describes how an authorized Codex client allocates main-agent and
subagent work. It does not install an unattended paid agent service. The active authorized client
performs pushes and pull requests, which allows ordinary `pull_request` and `push` workflows to run;
GitHub Actions does not create code pull requests using `GITHUB_TOKEN`, avoiding the event-chaining
restriction of automation-created events.

## Candidate contract

A release candidate is not a release. Candidate preparation must:

- start from an accepted integrated commit;
- build OCI and offline artifacts once;
- record application, manifest, and SQLite schema versions independently;
- record source commit, OCI labels, byte or registry digests, SBOM, and relevant test evidence;
- install and test the exact built artifacts by immutable digest;
- retain diagnostic and compatibility evidence with the candidate identity.

No later rebuild inherits the earlier evidence. Stable publication, a stable channel, `latest`, or
production activation requires the separate owner decision reserved in the project mandate.

### Upstream container candidate verification

A local mutable tag is not evidence of the current registry image. Before deciding that an
upstream CVE or runtime blocker is present or resolved, run:

```text
make container-candidate-audit
```

Override `CONTAINER_BUILD_CANDIDATE`, `CONTAINER_RUNTIME_CANDIDATE`, or
`CONTAINER_CANDIDATE_OUTPUT` when evaluating different candidates. The command handles the build
and runtime bases independently. For each one it fresh-pulls the tag, resolves the current remote
manifest digest, explicitly pulls `tag@sha256:...`, and uses only that immutable reference for
container runtime, distribution package and HIGH/CRITICAL Trivy checks. The versioned Trivy
container is itself fresh-pulled and resolved to an immutable digest. Each run downloads a current
vulnerability database into an empty, run-local cache before scanning; no Docker login or host
scanner installation is required for anonymously accessible public registries. Registry
authentication may still be necessary for private candidates or when anonymous rate limits apply.

The generated `report.json` records tag, resolved digest, platform, Node, Bun, Python, Java,
OpenSSL, glibc, Git and Python-linked SQLite observations and relevant Debian or Alpine packages.
For OCI builds, the Bun frontend stage installs from the existing npm lockfile in frozen mode
with package lifecycle scripts disabled. Developer and CI frontend checks continue to use Node/npm
and the same lockfile. The OCI frontend and Python stages apply distribution updates before
installing project dependencies. Retain the scans of the immutable upstream bases and independently
scan the exact built frontend stage and final runtime. Compare any findings with their installed
package revisions and vendor advisories. The Alpine runtime
installs patched distribution packages during the build and removes the Python installation tooling
after checking the installed dependencies. Keep the upstream base and final OCI archive scans separate.
Separate Trivy JSON files retain the scanner
findings and their advisory data sources. These files contain no credentials and are run evidence,
not repository product documentation.
The command exits unsuccessfully when HIGH/CRITICAL findings remain; a generated report is not a
release approval.
Resolve scanner findings against the applicable official distribution or upstream advisory before
claiming affectedness, a fix, or a release decision. A missing Docker daemon, registry response,
scanner, valid Trivy JSON result, or official advisory comparison leaves that decision blocked. Do not
add suppressions or exceptions without a separately approved, time-limited justification.

## Historical 0.1.0 foundation

The 0.1.0 foundation used application version `0.1.0.dev0`. The technical 0.1.0 foundation evidence is integrated at
commit `07fe353a896b83a29ee8013bddb80ef638e50c56`. Hosted run `44811562483` passed
`quality` and `gitea-integration` on that exact clean Linux checkout; artifact `14668890407` records
all required checks, controlled failure exit 86 with diagnostics, and successful run-local and
outer cleanup. Active ruleset
`27751371` requires both contexts on current code, pull requests and resolved threads, with no bypass
actors and deletion/non-fast-forward protection.

The complete acceptance classification, dependent delivery cycles and restart/resume evidence are
recorded in [the 0.1.0 foundation report](verification-0.1.0-foundation.md). The report-integration
merge and its final main check are durable GitHub evidence on Issue #5. No OCI/offline release
candidate was built, tagged or published for 0.1.0; stable publication remains a separate owner
decision.


## 0.2 first-import candidate

The application candidate uses Python version `0.2.0rc1` and equivalent frontend SemVer
`0.2.0-rc.1`. The API reports the application version instead of a separate scaffold constant.
Manifest v1/v2 and SQLite schema 12 are unchanged. This version is a candidate identifier,
not stable publication. Exact candidate records and acceptance belong to Issue #11 and its
Actions artifacts; the issue remains open until all required evidence is inspected.

Use the integrated commit to build once, keep the resulting image identity through the complete
runtime/reference-Compose/browser/Gitea tests, then retain that same image as an offline OCI
archive. Record the image configuration digest and archive byte SHA-256 separately. Include a
package inventory/SBOM from the tested image, build labels, platform, versions and the successful
report. A separately built architecture has its own identity and evidence. The documented
Compose installation must use the accepted image, not silently rebuild it. No `latest` or stable
release is published by milestone acceptance.


## 0.3 directory candidate

The application candidate uses Python `0.3.0rc1` and frontend SemVer `0.3.0-rc.1`.
Manifest v1/v2 bytes and digests remain unchanged. SQLite schema 15 adds local identity decisions,
directory settings and bootstrap execution records through the existing migration chain; these
versions are independent. Candidate acceptance requires the same build-once evidence described
above plus an upgrade from the accepted 0.2 image/state, retained bindings/baselines/unknown outcomes,
and the real directory desktop workflows. Issue #16 owns exact image and run evidence. Merely
changing the version does not accept or publish a release.

Audit the distributions actually installed in the retained image, including the installer, rather
than treating an empty repository-alert list as image evidence. The application explicitly pins
Starlette alongside FastAPI so its security-compatible resolution is reviewable; the OCI build
updates pip before installing GitFerry. Record the inventory, advisory database result and scan
scope with the candidate. A Python dependency audit is not an OS-package or full-image security
scan. A replacement image requires its own functional and upgrade evidence.

## 0.5 roundtrip candidate

The application candidate uses Python `0.5.0rc2` and frontend SemVer `0.5.0-rc.2`.
The application version is independent of the inner manifest v1/v2, the v6 Git and metadata
return package and SQLite schema 21. Run the file-only desktop roundtrip, recovery and package
rejection tests against the retained OCI image. Record the integrated source commit, platform,
image and offline archive digests, package inventory and checks in Issue #26.

### Opt-in image for a host without getrandom

GitFerry's standard Alpine Git can fail to create temporary files on Linux kernels
where `getrandom()` returns `ENOSYS`. An opt-in overlay builds the same upstream Git
release with its `/dev/urandom` backend. It replaces Git and the associated HTTP(S)
helper while retaining the base image's application version, paths and non-root
runtime. The base must be an already identified and verified GitFerry OCI image
with Alpine Git 2.56.1. Use a candidate archive and verify its recorded SHA-256
before loading it. If the base comes from a registry, use its immutable digest.
The overlay requires a Docker build frontend supporting `ADD --checksum`.

From the repository root, build this on a current Linux Docker host for the NAS's
architecture. The example uses a previously loaded, verified local ARM64 archive retagged as
`gitferry:verified-local`.

```sh
docker build --platform linux/arm64 \
  --build-arg GITFERRY_BASE_IMAGE=gitferry:verified-local \
  -f containers/gitferry-legacy.Dockerfile -t gitferry:legacy-local .
docker image save -o gitferry-legacy-local.tar gitferry:legacy-local
```

Record the new image and archive digests. The overlay has its own acceptance
evidence. To check a pair of existing local images, run the disposable
`tests/legacy-host/run.sh STOCK_IMAGE COMPATIBILITY_IMAGE` probe. It installs lab
tools in temporary containers and uses synthetic repositories, loopback HTTPS and
a temporary state store. Its injected syscall error and reported kernel version
are a regression test. Actual hardware, DSM and container-engine compatibility
require a test on the intended host. The local prototype record identifies the
Linux/arm64 compatibility image, Git 2.56.1, the pinned source checksum, the
reported simulated kernel `3.10.108`, injected `getrandom()` `ENOSYS`, successful
`/dev/urandom` use, verified HTTPS, rejection of an untrusted certificate,
application restart with persisted state, and the absence of a DSM hardware test.
The probe also publishes a synthetic package into a new target under the host's
supported kernel, preserves an occupied target, and injects `renameat2()`
`ENOSYS` alongside `getrandom()` `ENOSYS`; on that simulated old kernel, receipt
fails closed and its staging directory is removed.
The recorded ENOSYS observation and its limits are tracked in [Issue #26](https://github.com/hackepeter87/GitFerry/issues/26).

Package directory receipt uses Linux `renameat2(RENAME_NOREPLACE)`: on a host
where that syscall returns `ENOSYS`, receipt fails closed, removes its staging
directory, and leaves both an empty destination and any existing target data
untouched. The disposable probe checks publication into an empty destination on
a supported kernel, refusal to replace an occupied target, and this injected
failure behavior. This is safe rejection evidence, not successful file-transfer
qualification for a kernel missing `renameat2()`. Use a current Linux host or VM
for package receipt when the NAS kernel lacks that syscall.

Before selecting an image on an older host, run the preflight against the exact
local image ID you intend to run:

```sh
IMAGE_ID=$(docker image inspect --format '{{.Id}}' gitferry:verified-local)
tests/legacy-host/preflight.sh "$IMAGE_ID"
```

The script reports the image ID, version, and platform, then runs a no-network
disposable container with a synthetic repository. The container and its temporary
directory are removed on success or failure. It needs no Gitea access, credentials,
or real repository. CI runs this same preflight against the image ID from its
standard `gitferry:dev` build.

If the command completes and prints both success lines, this image's Python-linked
OpenSSL random source and Git temporary-file path worked on this host during the
check. A Python/OpenSSL failure points to the runtime's random source; a Git
failure, especially `unable to get random bytes for temporary file`, points to
Git's random source. In either case, keep the standard image unchanged and run
GitFerry on a current Linux host or VM with a supported kernel, while leaving an
existing Gitea server on the NAS if needed. This is a local check, not hardware
qualification. Injected `ENOSYS` tests model a kernel limitation and do not show
that any DSM release or Synology model is supported. Use the compatibility image
only after checking the actual intended host. Keep TLS verification enabled.
Check the Gitea server separately if it also runs Git on the older NAS.

The simulated compatibility probe also replaces the disposable container's entropy device with
an unreadable fixture and requires an explicit Git failure before indexing its synthetic file.
