# Package storage and capacity checks

GitFerry uses the configured local package and work directories. Keep them on
persistent storage owned by the service account. Package bytes stay on disk and
the application checks demand per filesystem, including when both directories
share a filesystem. When upload staging is on a separate mount under the work
directory, the check uses that staging filesystem.

Managed uploads check space before accepting the body. The estimate includes
the incoming archive and its possible extracted copy. Stored ZIP entries have
no compression, so the declared archive size bounds the uncompressed file bytes.
Before extracting or resuming, GitFerry checks the remaining growth again.
The margin per checked filesystem is the larger of 256 MiB or 10% of the
estimated growth. After ZIP inventory and trust validation, extraction checks
round each file to the destination filesystem block size, account for directory
entry space, and compare the required file and directory inodes with free inode
counts when the filesystem reports them. The retained legacy proof path uses
the same check on its temporary work-directory extraction. The existing writer lock serializes these checks with
application operations. Other processes can still consume filesystem space, so
a later write may fail with the original storage error.

A low-space response shows the affected stage, required bytes, available
bytes and the shortfall. After freeing or adding space, resume validation for
the same saved upload. A completed archive and its package evidence remain
available under the same local reference.

Before creating a downloadable export, GitFerry also checks the destination
filesystem for the captured payload, ZIP records and signature overhead. If
there is too little space, the export status reports `export-storage-insufficient`.
The captured data stays available, so retry can assemble the archive without
reading the source again. This check covers archive assembly after capture.

Run the synthetic signed upload measurement in a new local directory:

```sh
.venv/bin/python tests/integration/measure-storage-stream.py run /path/to/NEW_DIRECTORY
```

The report records the source commit, platform, peak verifier RSS and sampled
allocated bytes for 8 MiB and 256 MiB Git payloads. Run from a clean checkout
when recording commit evidence. The test creates temporary payloads and leaves
them in the output directory so they can be inspected or removed after saving
the JSON report. Measured 30 GB acceptance remains a separate gate.

Set `GITFERRY_TRANSFER_STORAGE_MAX_BYTES` to an integer byte limit to also
cap estimated growth against filesystem occupancy. Preflight applies it once per
transfer filesystem, including shared package and work roots, and counts the
space occupied by other processes. The independent state filesystem retains its
own free-space reserve. The limit is a conservative admission check. Use a
capacity-limited local filesystem for a hard limit during writes.

## Keep transfer growth away from durable state

For large transfers, provision two separately capacity-limited Linux filesystems.
Mount one at the parent directory of the state database. Mount the other for
both package and work directories so completed captures can publish by an
atomic same-filesystem move. Reserve storage for SQLite and its WAL on the
state filesystem. The capacity boundary is enforced by the filesystem and
requires adequate backing storage on the host.

Set `GITFERRY_DATA_MOUNT` to the transfer mount path inside the container.
For example, mount your two prepared filesystems at `/gitferry-state` and
`/gitferry-data` and set:

```dotenv
GITFERRY_STATE_DB=/gitferry-state/gitferry.sqlite3
GITFERRY_DATA_MOUNT=/gitferry-data
GITFERRY_PACKAGE_DIR=/gitferry-data/packages
GITFERRY_WORK_DIR=/gitferry-data/work
```

Create the package and work directories on the mounted filesystem before the
first start. The runtime account must own the directories and have private
write access. With this profile, startup rejects missing or symlinked mounts,
directories outside the data mount, and state and data on the same filesystem.
Source capture and archive delivery recheck the layout before using their
working paths. A missing mount must be restored before restarting an affected
job.

The managed export worker budgets three times the observed Git-size estimate,
twice the known payload bytes, and 64 MiB for capture overhead. It checks this
before cloning or downloading payloads. Earlier and return selections without
inventory use the 64 MiB overhead estimate. Unknown sizes and growth after
inventory can exceed the estimate. The bounded profile checks a separate 64 MiB
state/WAL growth budget with the normal safety margin. The local source CLI
uses the same preflight when the profile is enabled.

A read-only, network-isolated Linux test checks this boundary with a real Git
clone and an intentionally small transfer filesystem. Pass the local OCI image
ID so the probe can use its Python and Git with the current checkout:

```sh
tests/integration/run-storage-mount-probe.sh sha256:LOCAL_IMAGE_ID
```

The test fills the transfer mount, verifies a real Git clone fails with
`ENOSPC`, writes and checks the separate SQLite state while the data filesystem
is full, and retries the clone after releasing its test allocation. It also
checks that the runtime rejects a missing mount. The small test filesystem is
for fault injection. Production data mounts need persistent storage sized for
capture, archives, retry evidence and the expected retained packages.

## Remove expired incomplete uploads

In the desktop workspace, open **Manage expired upload cleanup** and confirm
the cleanup. The local equivalent uses the configured state, package and work
paths:

```sh
gitferry storage cleanup-expired-uploads --database /path/to/STATE.sqlite3 --confirm
```

Cleanup considers incomplete uploads left receiving or cancelled for more than
one day. It preserves cancelled receipts and records a staging-expiry event.
Cleanup takes the same local writer lock used by uploads and checks the private
part's ownership marker against the recorded upload and state file identity.
Archives with verified or retained evidence, active uploads, and legacy parts
without ownership evidence are preserved. Copying an SQLite database into
another local state file does not transfer ownership of the original temporary
parts. The report lists removed and protected candidates and reports failed
checks without host paths. This command handles incomplete upload parts.

An admitted upload can use **Release redundant ZIP** after one day. This
explicit action verifies the upload's ownership marker, retained package,
receipt, signer policy and exact archive digest. Active and unresolved work
blocks release. The extracted package, detached proof and local receipt remain
available. The release intent is durable, so retry the same action if the
process stopped after removing the file. The report counts bytes removed by the
current action and does not infer a change in filesystem free space.

```sh
gitferry storage release-ready-archive --database STATE.sqlite3 --upload-id UPLOAD_ID --confirm
```

Keep the original file outside GitFerry if it is needed as a portable archive.
The retention action only operates on the receiver's redundant managed copy.

The desktop control also shows available and occupied filesystem capacity,
current upload limits, the sizing reserve and how many archive verification
records are retained. The capacity view describes the filesystems, including
space used by other processes, without revealing local paths or host device
identifiers.
